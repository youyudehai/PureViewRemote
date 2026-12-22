#!/usr/bin/env bash
# Linux x86_64 build host. Requires rustup, curl, unzip, Git, a C compiler
# and the Android NDK (tested with 28.2.13676358). Run before assembling the APK.
set -euo pipefail
here=$(cd -- "$(dirname -- "$0")" && pwd)
ndk=${ANDROID_NDK_HOME:-${ANDROID_NDK_ROOT:-${ANDROID_HOME:-}/ndk/28.2.13676358}}
tools="$ndk/toolchains/llvm/prebuilt/linux-x86_64/bin"
if [[ ! -x "$tools/aarch64-linux-android26-clang" ]]; then
    echo "Set ANDROID_NDK_HOME to the Android NDK directory." >&2
    exit 1
fi

src=$(mktemp -d)
trap 'rm -rf -- "$src"' EXIT
cd "$src"
download() {
    curl --fail --location --retry 3 --silent --show-error "$1" -o "$2"
    printf '%s  %s\n' "$3" "$2" | sha256sum --check
}

# EasyTier v2.6.4, same protocol version as the bundled Windows peer.
commit=8428a89d2dabc94c97d370ec607c6ca142473626
download "https://codeload.github.com/EasyTier/EasyTier/tar.gz/$commit" source.tgz \
    37fb83c61d16e5a1a88354eb96d0caf526748ffd92364ac22ffad09316bb337c
tar -xzf source.tgz --strip-components=1

# PureView has no need for the easytier-cli control API. Android apps share
# localhost, so even a loopback-only management listener is inappropriate.
# Keep the port-forward service but omit the separate management endpoint.
core=easytier/src/core.rs
sed -i -e '/^    rpc_service::ApiRpcServer,$/d' \
       -e '/^    let _rpc_server = ApiRpcServer::new($/,/^    \.await?;$/d' "$core"
printf '%s  %s\n' 70b9ae6115547f625a63f7ba797fbdab1da2819724bd79013db046e5160e0bfd \
    "$core" | sha256sum --check

# An Android process may be terminated without onDestroy(). Its private
# ProcessBuilder pipe then reaches EOF, so the child must stop forwarding too.
cat > parent-watcher.rs <<'EOF'
    if std::env::var("PUREVIEW_PARENT_PIPE").as_deref() == Ok("1") {
        std::thread::spawn(|| {
            let _ = std::io::copy(&mut std::io::stdin().lock(), &mut std::io::sink());
            std::process::exit(0);
        });
    }
EOF
main=easytier/src/easytier-core.rs
sed -i '/^async fn main() -> std::process::ExitCode {$/r parent-watcher.rs' "$main"
printf '%s  %s\n' d25cb3e58bdb2c172ee72b770ae91c12cc1c06e0da3975d90239347a55fca6ce \
    "$main" | sha256sum --check

# smoltcp's default 8 KiB UDP receive ring holds just six 1200-byte video
# datagrams. Absorb a short relay burst before the localhost forwarder runs.
# Keep the change local to the forwarding stack, with no extra playout delay.
forward=easytier/src/gateway/socks5.rs
sed -i '/^                    tcp_tx_size: 1024 \* 128,$/a\
                    udp_rx_size: 128 * 1024,\
                    udp_rx_meta_size: 128,' "$forward"
printf '%s  %s\n' df13b5bf3d0628196c110a93df8f278d806f6e9f7d78e89279ed545ea89b3913 \
    "$forward" | sha256sum --check

download https://github.com/protocolbuffers/protobuf/releases/download/v31.1/protoc-31.1-linux-x86_64.zip protoc.zip \
    96553041f1a91ea0efee963cb16f462f5985b4d65365f3907414c360044d8065
unzip -q protoc.zip -d protoc
export PATH="$src/protoc/bin:$PATH"

target=aarch64-linux-android
rustup toolchain install 1.95.0 --profile minimal --target "$target" --no-self-update
export CC_aarch64_linux_android="$tools/aarch64-linux-android26-clang"
export CXX_aarch64_linux_android="$tools/aarch64-linux-android26-clang++"
export AR_aarch64_linux_android="$tools/llvm-ar"
export CARGO_TARGET_AARCH64_LINUX_ANDROID_LINKER="$CC_aarch64_linux_android"
export CARGO_TARGET_AARCH64_LINUX_ANDROID_RUSTFLAGS="-C link-arg=-Wl,-z,max-page-size=16384"
export CARGO_NET_GIT_FETCH_WITH_CLI=true CARGO_PROFILE_RELEASE_LTO=off
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=128 CARGO_PROFILE_RELEASE_OPT_LEVEL=1
export CARGO_PROFILE_RELEASE_STRIP=true CARGO_PROFILE_RELEASE_DEBUG=0
export CARGO_TARGET_DIR="$src/target"

# Upstream's mobile launcher requires tun and magic-dns to compile. PureView
# passes --no-tun at runtime. socks5 provides the local port-forward service
# and wireguard enables ring-backed authenticated encryption.
cargo +1.95.0 build --locked --release --target "$target" -p easytier \
    --bin easytier-core --no-default-features --features wireguard,tun,smoltcp,socks5,magic-dns

# Android extracts the PIE as a private native library. Reject a host/glibc
# executable or a shared object without an Android interpreter.
binary="$CARGO_TARGET_DIR/$target/release/easytier-core"
"$tools/llvm-readelf" -hld "$binary" > elf-info
grep -Eq 'Machine: +AArch64' elf-info
grep -Eq 'Type: +DYN' elf-info
grep -Fq 'Requesting program interpreter: /system/bin/linker64' elf-info
dest="$here/app/src/main/jniLibs/arm64-v8a/libeasytier_core.so"
install -D -m755 "$binary" "$dest"
sha256sum "$dest"
