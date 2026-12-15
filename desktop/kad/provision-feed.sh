#!/bin/bash
# Run as root on the pinned Office host. Read one dedicated public key on stdin.
set -euo pipefail
[[ $EUID -eq 0 && -f "$1" && ! -L "$1" && -f "$2" && ! -L "$2" ]]
[[ $(sha256sum "$2" | cut -d' ' -f1) == c98889922d9f7e267abcce87e115de28631b0ee45de39d5826e3bbe94e173630 ]]
IFS= read -r key
[[ $key =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+\ sro-kad-feed$ ]]
ssh-keygen -lf /dev/stdin <<<"$key"
home=/var/lib/sro-kad-feed
feed=/var/www/sro-office/kad-desktop
if ! id srokad >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$home" --no-create-home --shell /bin/sh srokad
fi
[[ $(getent passwd srokad | cut -d: -f6) == "$home" && $(id -gn srokad) == srokad ]]
for path in "$home" "$home/.ssh" "$feed" /var/www/sro-office; do
    [[ ! -L "$path" ]]
done
install -d -o root -g root -m 755 "$home" "$home/.ssh"
install -d -o srokad -g srokad -m 755 "$feed"
entry="restrict,command=\"/usr/bin/python3 -I $home/publish.py --receive\" $key"
auth="$home/.ssh/authorized_keys"
[[ ! -L "$auth" && ( ! -e "$auth" || $(cat "$auth") == "$entry" ) ]]
install -o root -g root -m 644 "$1" "$home/publish.py.new"
openssl x509 -in "$2" -inform DER -pubkey -noout > "$home/signer.pem.new"
chmod 644 "$home/signer.pem.new"
mv -T "$home/signer.pem.new" "$home/signer.pem"
mv -T "$home/publish.py.new" "$home/publish.py"
/usr/bin/python3 -I "$home/publish.py" --help >/dev/null
if [[ ! -e "$auth" ]]; then
    printf '%s\n' "$entry" > "$auth"
    chmod 644 "$auth"
fi
