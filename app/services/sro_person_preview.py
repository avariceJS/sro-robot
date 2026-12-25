"""Read-only browser handoff for the official SROArbitr person form."""

from urllib.parse import urljoin

from playwright.sync_api import Error as BrowserError

from sro_robot.core.models import DebtorCard
from sro_robot.core.morph import guess_sex
from sro_robot.platform import SroClient, SroError
from sro_robot.platform.client import check_search_transport
from sro_robot.scenarios.person_card import ADDRESS_KIND_OPTIONS, CARD_STATUS, PersonCardScenario

from ..settings import settings
from . import auth, tasks


def existing_target(client: SroClient, card: DebtorCard, *, before_add: bool = False) -> str | None:
    """Find one exact registry identity through ordinary read-only search."""
    if not card.form_inn and not before_add:
        return None
    if before_add and not card.form_inn and (
        (card.inn.value or "").strip() or not (card.last_name.value or "").strip()
        or not (card.first_name.value or "").strip()
    ):
        raise SroError("Incomplete or invalid person identity", code="person_lookup_invalid")
    client.ensure_logged_in()
    scenario = PersonCardScenario()
    registry = scenario.registry(client)
    registry.open()
    if before_add:
        # WebForms may leave the old rows visible until the POST finishes.
        # The name and the action link can point to the same person GUID.
        list_url = urljoin(client.cfg.base_url, scenario.list_path)
        queries = (card.form_inn, card.fio) if card.form_inn else (card.fio,)
        for query in queries:
            client.el("search_input").fill(query)
            with client.page.expect_navigation(wait_until="domcontentloaded") as navigation:
                client.el("search_button").click()
            response = navigation.value
            check_search_transport(response, list_url)
            if (not response or response.request.method != "POST" or response.status != 200
                    or response.url != list_url or client.page.url != list_url or not client.is_logged_in()
                    or client.el("search_input").input_value().strip() != query
                    or not client.el("add_button").is_visible()):
                raise SroError("Unconfirmed person search", code="person_lookup_invalid")
            targets = set(client.page.locator("a[href*='person_card.aspx?' i]").evaluate_all(
                "(links) => links.map(link => link.href)"
            ))
            if targets:
                client.registry_match_seen = True
                break
            # A missing selector or a partial list cannot establish absence.
            count = client.page.locator("#ctl00_pContent_txt_cnt")
            if count.count() != 1 or " ".join(count.inner_text().split()) != "Нет записей":
                raise SroError("Person registry did not confirm absence", code="person_lookup_invalid")
    else:
        targets = [urljoin(client.page.url, hit.card_url) for hit in registry.search(card.form_inn)]
    if not targets:
        return None
    # Even a single namesake with an empty INN is not a verified identity.
    if not card.form_inn or len(targets) != 1:
        raise SroError("Person registry lookup was ambiguous", code="person_card_possible_duplicate")
    url = targets.pop()
    if not tasks._verified_person_record_url(url):
        raise SroError("Unexpected person lookup URL", code="person_lookup_invalid")
    client.goto(url)
    client.el("inn").wait_for(state="visible")
    vendor_fio = " ".join(
        value for key in ("last_name", "first_name", "middle_name")
        if (value := client.el(key).input_value().strip())
    )
    if (client.page.url != url or not client.is_logged_in()
            or client.el("inn").input_value().strip() != card.form_inn
            or vendor_fio.casefold() != card.fio.casefold()):
        raise SroError("Person registry values did not match", code="person_card_possible_duplicate")
    return url


def new_target(client: SroClient, card: DebtorCard, scenario: PersonCardScenario, *, fresh: bool = False) -> str:
    """Wait for the identified blank from the single guarded Add postback."""
    client.ensure_logged_in()
    registry = scenario.registry(client)
    if not fresh:
        registry.open()
        if registry.search(card.fio):
            raise SroError("Person registry match found", code="person_card_possible_duplicate")
    registry.open()
    client.arm_owned_person_add()
    with client.page.expect_response(
        lambda response: response.request.method == "POST"
        and response.request.is_navigation_request()
        and response.request.frame == client.page.main_frame
        and "/register/person_list.aspx" in response.url,
        timeout=client.cfg.timeout_ms,
    ) as add_response:
        registry.click_add()
    if not 200 <= add_response.value.status < 400:
        raise SroError("SRO Add response was not confirmed", code="new_person_identity_unbound")
    client.page.wait_for_url(tasks._verified_person_record_url, timeout=client.cfg.timeout_ms)
    if not client.owned_person_add_observed():
        raise SroError("No matching person Add request was observed", code="new_person_identity_unbound")
    url = client.page.url
    client.el("last_name").wait_for(state="visible")
    scenario._require_blank_new_card(client, url)
    return url


def payload(card: DebtorCard, url: str, *, blank: bool) -> dict:
    if not tasks._verified_person_record_url(url):
        raise ValueError("Invalid SRO person card destination")
    result = {
        "url": url,
        "blank": blank,
        "fields": {
            "last_name": card.last_name.value or "",
            "first_name": card.first_name.value or "",
            "middle_name": card.middle_name.value or "",
            "inn": card.form_inn or "",
            "comment": card.case_number.value or "",
            "sex_select": guess_sex(card.middle_name.value or "", card.first_name.value or "") or "",
            "status_select": CARD_STATUS,
        },
    }
    if blank and (line := " ".join((card.address.value or "").split())):
        result["address"] = {
            "line": line,
            "label": ADDRESS_KIND_OPTIONS.get(card.address_kind.value, "Адрес должника"),
        }
    return result


def read_existing_form(db, user_id: int, person: DebtorCard) -> dict:
    session = auth.active_external_state(db, user_id, settings.secret_key)
    if session is None:
        raise SroError("No current SRO session", code="external_session_expired")
    try:
        with SroClient(dry_run=True, prepare_only=True, session_state=session[1]) as client:
            url = existing_target(client, person)
    except BrowserError as exc:
        raise SroError("Could not read the SRO registry", code="person_lookup_invalid") from exc
    if url is None:
        raise SroError("No existing person in SRO", code="person_preview_no_match")
    return payload(person, url, blank=False)
