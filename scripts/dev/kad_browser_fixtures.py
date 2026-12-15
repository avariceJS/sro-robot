"""Synthetic offline public pages shared by the browser and desktop acceptance runs."""

KAD_ORIGIN = "https://kad.arbitr.ru"
CASE = "А41-58/2026"
CARD_ID = "11111111-2222-4333-8444-555555555555"
ACT_ID_EARLIER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
ACT_ID_SELECTED = "99999999-8888-4777-8666-555555555555"
ACT_DATE = "2026-02-10"
SELECTED_LABEL = "Синтетическое определение о принятии заявления.pdf"
SELECTED_PDF_PATH = f"/Kad/PdfDocument/{CARD_ID}/{ACT_ID_SELECTED}/selected-act.pdf"


def search_fixture() -> str:
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><title>Картотека арбитражных дел</title>
<style>body{{font:16px sans-serif}} .tag{{display:inline-block}} i{{display:inline-block;width:18px;height:18px}}</style></head>
<body><main><input placeholder="например, А50-5568/08">
<div id="sug-cases"><div class="tag"><i class="b-icon add"></i></div></div>
<div id="b-form-submit"><button type="submit">Найти</button></div>
<div id="results"><p>Укажите атрибуты дела для поиска</p></div></main>
<script>
window.syntheticSearchSubmissions=0;
const input=document.querySelector('input[placeholder="например, А50-5568/08"]');
document.querySelector('#sug-cases .tag > i.b-icon.add').addEventListener('click',()=>{{
 const tag=document.createElement('span');tag.className='tag added';
 const committed=document.createElement('input');committed.value=input.value;tag.append(committed);
 document.querySelector('#sug-cases').append(tag);input.value='';
}});
document.querySelector('#b-form-submit button[type=submit]').addEventListener('click',event=>{{
 event.preventDefault();window.syntheticSearchSubmissions++;
 const committed=document.querySelector('#sug-cases .tag.added input').value;
 document.querySelector('#results').innerHTML=`<p>Найдено 1 дело</p><table><tbody><tr><td>${{committed}}</td><td><a href="https://kad.arbitr.ru/Card/{CARD_ID}">${{committed}}</a></td></tr></tbody></table>`;
}});
</script></body></html>"""


def card_fixture() -> str:
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>{CASE}</title></head>
<body><h1>{CASE} · Арбитражный суд</h1><section>
<div class="b-chrono-item-header"><span class="b-case-instance-number">{CASE}</span><button class="b-collapse js-collapse" type="button">Развернуть</button></div>
<div class="js-chrono-items-container" style="display:none">
<div class="js-chrono-items-wrapper"><article class="js-chrono-item" data-date="13.02.2026">Событие без PDF</article></div>
<div class="js-chrono-pagination">
  <button class="js-chrono-pagination-pager-item js-chrono-pagination-pager-item--active" data-page_num="1">1</button>
  <button class="js-chrono-pagination-pager-item" data-page_num="2">2</button>
  <button class="js-chrono-pagination-pager-item" data-page_num="3">3</button>
</div></div></section>
<template id="older-documents">
  <article class="js-chrono-item" data-date="10.02.2026"><span class="case-date">10.02.2026</span>
  <a href="{KAD_ORIGIN}{SELECTED_PDF_PATH}">{SELECTED_LABEL}</a></article>
  <article class="js-chrono-item" data-date="09.02.2026"><span class="case-date">09.02.2026</span>
  <a href="{KAD_ORIGIN}/Kad/PdfDocument/{CARD_ID}/{ACT_ID_EARLIER}/earlier.pdf">Ранее опубликованный акт.pdf</a></article>
</template>
<script>
document.querySelector('.b-collapse.js-collapse').addEventListener('click',event=>{{
 const header=event.currentTarget.closest('.b-chrono-item-header');header.classList.add('b-chrono-item-header-expanded');
 header.nextElementSibling.style.display='block';
}});
document.querySelector('.js-chrono-pagination').addEventListener('click', event => {{
 const page = event.target.dataset.page_num;
 if (!page) return;
 document.querySelector('.js-chrono-pagination-pager-item--active').classList.remove('js-chrono-pagination-pager-item--active');
 event.target.classList.add('js-chrono-pagination-pager-item--active');
 const events = document.querySelector('.js-chrono-items-wrapper');
 setTimeout(() => {{
   if (page === '2') events.innerHTML = '<article class="js-chrono-item" data-date="12.02.2026">Другое событие без PDF</article>';
   if (page === '3') events.replaceChildren(document.querySelector('#older-documents').content.cloneNode(true));
 }}, 400);
}});
</script></body></html>"""
