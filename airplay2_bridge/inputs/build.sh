#!/bin/sh
# This script is run only in the Debian builder stage, from /input.
set -eu
mkdir -p /src/receiver /src/nqptp-1.2.9 /src/shairport-sync-5.9 /out/bridge
tar -xzf nqptp-1.2.9.tar.gz -C /src/nqptp-1.2.9 --strip-components=1
tar -xzf shairport-sync-5.9.tar.gz -C /src/shairport-sync-5.9 --strip-components=1
tar -xzf receiver-0.11.0.tar.gz -C /src/receiver --strip-components=1
cp /src/receiver/airplay2/bundle.sh /src/receiver/airplay2/patches/shairport-sync-remote-pipe.patch .

# Preserve source notices before autoreconf, compilation or patching.
docs=/out/ma-airplay2/licenses
mkdir -p "$docs/shairport-sync" "$docs/debian"
cp -R /src/nqptp-1.2.9 "$docs/nqptp"
cp THIRD_PARTY.md SHA256SUMS fetch.py build.sh bundle.sh shairport-sync-remote-pipe.patch "$docs/"
(
    cd /src/shairport-sync-5.9
    cp AUTHORS COPYING LICENSES "$docs/shairport-sync/"
    cp tinyhttp/LICENSE "$docs/shairport-sync/tinyhttp-LICENSE"
    # Retain copyright and license headers referenced by LICENSES.
    for source in *.[ch] */*.[ch] */*/*.[ch] FFTConvolver/*.cpp; do
        [ -f "$source" ] || continue
        echo "---- $source ----"
        awk '/^\/\*/ { block=1 } block { print; if (/\*\//) block=0; next }
             /^\/\// { print; next } NF { exit }' "$source"
    done > "$docs/shairport-sync/source-notices.txt"
)
(
    cd /src/nqptp-1.2.9
    autoreconf -fi
    ./configure
    make -j2
)
(
    cd /src/shairport-sync-5.9
    # Keep the existing named-pipe transport and metadata-based mDNS.
    # The newer, separate MediaRemote relay is not part of this bridge.
    patch -p1 --batch --fuzz=0 < /input/shairport-sync-remote-pipe.patch
    autoreconf -fi
    ./configure --enable-option-checking=fatal --with-airplay-2 \
        --with-blockaudio --with-pipe --with-stdout --with-metadata \
        --with-metadata-pipe --with-remote-pipe --without-mrp-relay \
        --without-avahi --without-dns-sd --with-ssl=openssl --sysconfdir=/etc
    make -j2
    nm shairport-sync | grep -q ' T remote_pipe_start$'
)
sh ./bundle.sh /src/shairport-sync-5.9/shairport-sync /src/nqptp-1.2.9/nqptp /out/ma-airplay2 5.9 1.2.9
sps=/out/ma-airplay2/bin/shairport-sync
nq=/out/ma-airplay2/bin/nqptp
version=$("$sps" --version)
test "${version%%-*}" = 5.9
for feature in AirPlay2 smi11 blockaudio pipe stdout metadata; do
    case "-$version-" in
        *-"$feature"-*) ;;
        *) echo "Missing Shairport feature: $feature" >&2; exit 1 ;;
    esac
done
"$nq" -V | grep -F 'Version: 1.2.9. Shared Memory Interface Version: smi11.'
strings "$sps" | grep -Fq 'metadata.remote_pipe_name'

# Same helper and unmodified configuration template as the former installer.
cp /src/receiver/LICENSE /src/receiver/NOTICE /src/receiver/better_airplay_receiver/shairport.py \
    /src/receiver/better_airplay_receiver/bin/shairport-sync.conf /out/bridge/
# Preserve the package notices for libraries collected by bundle.sh.
ldd /src/shairport-sync-5.9/shairport-sync /src/nqptp-1.2.9/nqptp | awk '/=> \// { print $3 }' | while read -r lib; do
    pkg=$(dpkg-query -S "$(readlink -f "$lib")" 2>/dev/null | sed -n '1s/:.*//p')
    if [ -n "$pkg" ] && [ -f "/usr/share/doc/$pkg/copyright" ]; then
        cp -L "/usr/share/doc/$pkg/copyright" "$docs/debian/$pkg"
    fi
done
