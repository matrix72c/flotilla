# BusyBox-only self-containment check: run in the built storage sandbox image with no network, mounts,
# or host environment. Every flotilla operation a storage sandbox performs is one of these applets.
set -e
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
B=/.flotilla/bin/busybox

# Applets a storage sandbox invokes by absolute path, plus those its PATH-resolved commands need.
list="$("$B" --list)"
for applet in sh sleep mkdir rm ls chown chmod cp mv true stat find awk env id base64; do
    case "
$list
" in
        *"
$applet
"*) ;;
        *) echo "storage sandbox BusyBox lacks applet: $applet" >&2; exit 1 ;;
    esac
done

# PATH-resolved applets must actually resolve: a storage sandbox's commands name them plainly.
mkdir /tmp/storage-path-check && rm -rf /tmp/storage-path-check
sleep 0

# Root is the identity a storage sandbox's chown/chmod operations assume.
[ "$("$B" id -u)" = 0 ] || { echo "storage sandbox must default to root" >&2; exit 1; }

# Clear a directory in place without replacing its inode: the operation that stages verifier
# output directories, exercised with nested directories, plain files, and a symlink.
work=/tmp/storage-clear-check
"$B" mkdir -p "$work/nested"
echo 1 >"$work/nested/payload"
echo 1 >"$work/reward.txt"
"$B" ln -s reward.txt "$work/link"
inode="$("$B" stat -c %i "$work")"
"$B" find "$work" -mindepth 1 -delete
[ -z "$("$B" ls -A "$work")" ] || { echo "find did not clear the directory" >&2; exit 1; }
[ "$("$B" stat -c %i "$work")" = "$inode" ] || { echo "find replaced the directory inode" >&2; exit 1; }
"$B" rm -rf "$work"

# Archive round trip through the binary that extracts task archives into trial volumes.
tree=/tmp/storage-tar-check
"$B" mkdir -p "$tree/src"
echo "storage sandbox self-containment" >"$tree/src/payload"
"$B" tar -cf "$tree/payload.tar" -C "$tree/src" .
"$B" mkdir "$tree/dst"
"$B" tar -xf "$tree/payload.tar" -C "$tree/dst"
"$B" cmp "$tree/src/payload" "$tree/dst/payload" || { echo "storage sandbox archive round trip failed" >&2; exit 1; }
"$B" rm -rf "$tree"

echo "storage_check ok"
