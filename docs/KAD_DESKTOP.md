# KAD desktop

Employees open **Открыть КАД в приложении** on the Office intake page or start
the installed application. The fixed `srokad://open` shortcut carries no job,
session or document. Sign in inside the application and enter the docket or list
there. The application opens the existing Office intake and review UI. Office
and KAD have their own persistent Chromium partitions, independent of the
default browser. Reactivation focuses the existing window, preserving work.

The desktop uses Electron because the browser extension requires APIs including
response-body capture that Electron's extension loader does not implement.
`desktop/kad/build.py` takes the store archive, with its local preview code
removed, and builds isolated preloads. The main process owns windows and the
DevTools connection to each selected KAD document. Only the matching top frame
can exchange helper messages. The page has no Node or debugging interface.
The Office worker still handles recognition. Recovery follows the existing
[receipt rules](KAD_HELPER_ADMIN.md). Check the Office intake history after a
restart, especially before repeating an interrupted single-document transfer.

## Developer Mac

Use Node 24, Python 3 and the running local Office. From the repository root:

```sh
npm ci --prefix desktop/kad --ignore-scripts
npm test --prefix desktop/kad
npm run package:local --prefix desktop/kad
open "desktop/kad/out/bin/SRO KAD Local-darwin-arm64/SRO KAD Local.app"
```

`npm start --prefix desktop/kad` runs the local code without packaging.
The local app targets only `http://127.0.0.1:8000`, uses its own profile and
registers only `srokad-local`. Choose TEST explicitly in the local Office.
The macOS bundle is ad hoc signed for local development. The smoke test uses
temporary partitions and synthetic HTTPS pages for both hosts, including the
shared three-page KAD fixture. No live credentials are required.

## Windows x64 delivery

The default `setup` channel uses Inno Setup 6 from the Windows runner.
Download [SroKadSetup.exe](https://sro-office.ru/kad-desktop/SroKadSetup.exe)
on Windows x64 (build 19041 or newer). Setup installs for the current user
under LocalAppData, adds desktop and Start shortcuts, and registers the fixed
`srokad` activation in HKCU. It does not import certificates, request
elevation, or change Windows protection. The internal signing identity has
no public reputation guarantee. Escalate blocks to the administrator. Use one
channel per profile to avoid competing protocol handlers.

On startup the installed client checks `setup.json` over HTTPS. It verifies
the versioned filename and SHA-256 with the embedded Office public key before
downloading. It checks the package hash on download and again before running
Setup at normal exit. Incomplete downloads are discarded at the next launch.
The installer waits for the old executable to unlock and keeps the separate
Electron profile. Plan a signed key transition or a fresh installation before
the embedded certificate expires. A matching subject alone cannot rotate keys.

Push checks run on Windows and macOS. The Windows job also packages an MSIX with a
disposable CI identity. CI and release builds reopen the signed package, compare
the executable and application archive with the build and check the launcher
and identity against the App Installer descriptor. CI discards the descriptor.
Never distribute the CI package to staff. For official
distribution configure the protected GitHub environment `kad-desktop` on
reviewed main only. Set variable `KAD_PUBLISHER` to the exact certificate
subject. Configure secrets `KAD_PFX_BASE64`, `KAD_PFX_PASSWORD` for the
organization's internal code-signing certificate and `KAD_FEED_KEY`
for a dedicated unprivileged SSH account `srokad` on the pinned Office host.
Keep the publisher and package name stable. For the fallback `msix` channel only, a local
administrator must import the public `app/web/static/SroKad.cer` into **Local
Computer → Trusted People**. Never install it as a root CA. Compare SHA-256
`C98889922D9F7E267ABCCE87E115DE28631B0EE45DE39D5826E3BBE94E173630`
with the administrator over a separate channel. This leaf expires 2029-12-14.
Deploy a replacement with the same publisher to all workstations before
switching the feed. Keep PFX and password private. The Mac owner's signing
directory is `~/.local/share/sro-kad-signing` and the password is in Keychain
under `SRO KAD Windows signing`. Only the public certificate belongs in source.
The signing job verifies it and timestamps the package. Protect release approval
and credentials independently from the Office deployment.

One-time host setup under [release authority](RELEASE_WORKFLOW.md) requires the
Office template and nginx location in this repository. Use the KAD-specific
`desktop/kad/known_hosts` after reconciling the Office host and HTTPS identity.
On the verified host run `bash provision-feed.sh /absolute/path/to/publish.py /absolute/path/to/SroKad.cer < feed.pub`
as root using the reviewed files from this directory and the dedicated **public**
key. This provisions `/var/www/sro-office/kad-desktop` and a restricted SSH
command. The receiver verifies a detached RSA signature over each filename and digest with the pinned public key before accepting bytes. The SSH key can only deliver named packages and descriptors, with no
interactive shell. Refresh the installed receiver when its protocol changes.
The package and descriptor are
public HTTPS files, free of Office credentials or profiles. Office shows the
links only when the corresponding production files are present. Verify TLS,
HTTP Range support and MIME types before the pilot.

Bump the desktop version separately from the helper version using
`npm version patch --prefix desktop/kad --no-git-tag-version`. Review the
changes, test and promote the verified commit under the existing branch rules.
For an authorized release run **KAD desktop** on main with **publish** selected
and choose the format. Select **manual_delivery** for a workstation upload of the
same signed artifact using the procedure below. The channels advance independently.
For MSIX, Windows checks the descriptor at launch and in the background. Install via the
downloaded `SroKad.appinstaller` so clients track the feed. A successful upload
does not establish that running clients have updated.

For Setup the publisher checks the immutable `SroKadSetup-X.Y.Z.exe` over
HTTPS before activating the signed index and the stable download link.
Reconcile all three URLs after an uncertain result. Verify the SHA-256 of
both downloads and the signature in the index against the original signed
artifact. For the same approved version, replaying the identical signed
artifact repairs an interrupted index or link switch. Never roll back the index.

For MSIX the publisher checks the HTTPS digest of the immutable MSIX before replacing
the descriptor atomically. If a transfer is interrupted, read back the two
URLs and compare hashes to the exact signed artifact from that run. To finish
the same authorized delivery, extract that signed artifact into an empty
`desktop/kad/out/feed` and run `python3 publish.py --key /path/to/feed-key`
from `desktop/kad` at the reviewed commit. Re-signing changes package bytes.
Rollback uses a higher desktop version with the previous verified source.

Verify on a managed Windows workstation with App Installer: first installation,
site activation after sign-in, explicit synthetic PDF choice through receipt
and review, cancellation, reactivation during search and update to the next
signed version with the same profile. This pilot is separate from CI packaging.

References: [Electron security](https://www.electronjs.org/docs/latest/tutorial/security),
[MSIX updates](https://learn.microsoft.com/windows/msix/app-installer/update-settings).
