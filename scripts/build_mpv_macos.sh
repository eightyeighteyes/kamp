#!/usr/bin/env bash
# scripts/build_mpv_macos.sh
#
# Builds the audio-only mpv Kamp ships on macOS, from source, with no Homebrew
# (KAMP-831). The macOS twin of scripts/build_mpv_windows.ps1.
#
# Usage:
#   pip install -r scripts/mpv-build-requirements.txt   # meson, ninja, pkgconf, jinja2
#   bash scripts/build_mpv_macos.sh <resources-dir>
#
# Writes <resources-dir>/mpv, unbundled: the "Bundle mpv dylibs" CI step then
# runs dylibbundler, which this script also builds, into $KAMP_MPV_WORK/deps/bin.
#
# Why no Homebrew: Homebrew stopped building bottles for Intel macOS in
# September 2026, so on the macos-15-intel runner every `brew install` compiled
# its whole dependency chain (cmake, OpenSSL, Python...) and the release build
# ran past half an hour. Every library mpv links is now built here, at a pinned
# version, for macOS 13 (KAMP-754's minos rule) and with header padding so
# dylibbundler can rewrite the install names (KAMP-754's Xcode 16 lesson).
#
# Nothing outside $DEPS may end up linked: pkg-config sees only our own .pc
# files, and the last step fails the build if mpv or any library we built
# links anything outside $DEPS and the system. That keeps the libraries
# preinstalled on the runner image (Homebrew's X11, glib, jpeg, lcms...) out
# of the bundle, where they used to leak in.

set -euo pipefail

OUT=${1:?usage: build_mpv_macos.sh <resources-dir>}
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
WORK=${KAMP_MPV_WORK:-/tmp/kamp-mpv}
SRC=$WORK/src
DEPS=$WORK/deps

# Pinned versions. libplacebo stays at the version the last Homebrew-era build
# picked (7.360.1, which mpv 0.41.0 shipped with); bump it deliberately.
FFMPEG_TAG=n7.1
LIBPLACEBO_TAG=v7.360.1
MPV_TAG=v0.41.0
LIBASS_TAG=0.17.5
FREETYPE_TAG=VER-2-14-3
FRIBIDI_TAG=v1.0.16
HARFBUZZ_TAG=12.3.2
DYLIBBUNDLER_TAG=1.0.5
# LuaJIT has no release tags: v2.1 is a rolling branch, so pin a commit.
LUAJIT_COMMIT=b82d612fe6d4d9901e63cb9fb9d7ddd201b03180

ARCH=$(uname -m)
export MACOSX_DEPLOYMENT_TARGET=13.0
CFLAGS="-arch $ARCH -mmacosx-version-min=13.0"
LDFLAGS="-arch $ARCH -mmacosx-version-min=13.0 -Wl,-headerpad_max_install_names"
JOBS=$(sysctl -n hw.ncpu)

for tool in meson ninja pkgconf git make; do
  command -v "$tool" >/dev/null || {
    echo "error: $tool not found (pip install -r scripts/mpv-build-requirements.txt)" >&2
    exit 1
  }
done
# Our pkg-config, seeing only our own libraries.
export PKG_CONFIG
PKG_CONFIG=$(command -v pkgconf)
export PKG_CONFIG_LIBDIR=$DEPS/lib/pkgconfig
unset PKG_CONFIG_PATH

rm -rf "$WORK"
mkdir -p "$SRC" "$DEPS/bin"

step() { echo; echo "==> $*"; }

clone() { # url tag dir
  git -c advice.detachedHead=false clone -q --depth=1 --branch "$2" "$1" "$SRC/$3"
}

meson_install() { # dir, extra meson args...
  local dir=$1
  shift
  (
    cd "$SRC/$dir"
    meson setup build \
      --prefix="$DEPS" --libdir=lib \
      --buildtype=release --default-library=shared --wrap-mode=nodownload \
      -Dc_args="$CFLAGS" -Dc_link_args="$LDFLAGS" \
      -Dcpp_args="$CFLAGS" -Dcpp_link_args="$LDFLAGS" \
      "$@"
    ninja -C build install
  )
}

step "dylibbundler $DYLIBBUNDLER_TAG"
clone https://github.com/auriamg/macdylibbundler.git "$DYLIBBUNDLER_TAG" dylibbundler
make -C "$SRC/dylibbundler" -j"$JOBS"
cp "$SRC/dylibbundler/dylibbundler" "$DEPS/bin/"

step "LuaJIT ${LUAJIT_COMMIT:0:12}"
# Lua must stay enabled: kamp_fade.lua runs pause/stop/resume (KAMP-519).
git init -q "$SRC/luajit"
git -C "$SRC/luajit" fetch -q --depth=1 https://github.com/LuaJIT/LuaJIT.git "$LUAJIT_COMMIT"
git -C "$SRC/luajit" -c advice.detachedHead=false checkout -q FETCH_HEAD
# LuaJIT's rolling version comes from the commit time, which the shallow
# fetch keeps. LDFLAGS reaches the dylib link through LDOPTIONS, so the
# header padding lands on libluajit too.
make -C "$SRC/luajit" -j"$JOBS" amalg PREFIX="$DEPS" \
  TARGET_CFLAGS="$CFLAGS" LDFLAGS="$LDFLAGS"
make -C "$SRC/luajit" install PREFIX="$DEPS"

step "FreeType $FREETYPE_TAG"
clone https://github.com/freetype/freetype.git "$FREETYPE_TAG" freetype
meson_install freetype \
  -Dbrotli=disabled -Dbzip2=disabled -Dharfbuzz=disabled -Dpng=disabled \
  -Dzlib=internal -Dtests=disabled

step "FriBidi $FRIBIDI_TAG"
clone https://github.com/fribidi/fribidi.git "$FRIBIDI_TAG" fribidi
meson_install fribidi -Ddocs=false -Dbin=false -Dtests=false

step "HarfBuzz $HARFBUZZ_TAG"
clone https://github.com/harfbuzz/harfbuzz.git "$HARFBUZZ_TAG" harfbuzz
meson_install harfbuzz \
  -Dglib=disabled -Dgobject=disabled -Dcairo=disabled -Dchafa=disabled \
  -Dicu=disabled -Dfreetype=enabled -Dtests=disabled -Dintrospection=disabled \
  -Ddocs=disabled -Dutilities=disabled

step "libass $LIBASS_TAG"
# mpv requires libass. Fonts come from Core Text, so no fontconfig.
clone https://github.com/libass/libass.git "$LIBASS_TAG" libass
meson_install libass \
  -Dfontconfig=disabled -Dcoretext=enabled -Ddirectwrite=disabled \
  -Dlibunibreak=disabled -Dasm=disabled -Drequire-system-font-provider=true \
  -Dtest=disabled -Dcompare=disabled -Dprofile=disabled -Dfuzz=disabled \
  -Dcheckasm=disabled

step "FFmpeg $FFMPEG_TAG"
# Built outside any package manager since KAMP-754: Homebrew's bottle targets
# macOS 14, and --disable-avfoundation drops libavdevice's reference to the
# macOS 14-only _AVCaptureDeviceTypeContinuityCamera symbol, which made dyld
# abort on macOS 13.
#
# FFmpeg autodetects some libraries by header and -l, not pkg-config, and the
# compiler searches /usr/local by default, so the runner image's Homebrew
# copies would be linked: every libav* linked Homebrew's libX11 until this
# list (the linkage check below caught it). None are needed for audio.
# zlib, bzlib and iconv stay: they come from the macOS SDK.
clone https://github.com/FFmpeg/FFmpeg.git "$FFMPEG_TAG" ffmpeg
(
  cd "$SRC/ffmpeg"
  ./configure \
    --prefix="$DEPS" \
    --arch="$ARCH" \
    --pkg-config="$PKG_CONFIG" \
    --extra-cflags="$CFLAGS" \
    --extra-ldflags="$LDFLAGS" \
    --enable-shared \
    --disable-static \
    --disable-programs \
    --disable-doc \
    --disable-avfoundation \
    --disable-lzma \
    --disable-xlib \
    --disable-libxcb \
    --disable-sdl2 \
    --disable-sndio \
    --disable-x86asm
  make -j"$JOBS"
  make install
)

step "libplacebo $LIBPLACEBO_TAG"
# Vulkan, OpenGL, shaderc and lcms off: Homebrew's bottle links MoltenVK,
# which uses macOS 14-only Metal APIs ("missing symbol called" on macOS 13).
clone https://code.videolan.org/videolan/libplacebo.git "$LIBPLACEBO_TAG" libplacebo
git -C "$SRC/libplacebo" submodule update -q --init --depth=1
meson_install libplacebo \
  -Dvulkan=disabled -Dopengl=disabled -Dshaderc=disabled -Dlcms=disabled \
  -Ddemos=false

step "mpv $MPV_TAG"
# Audio only: CoreAudio output, FFmpeg decoding, Lua for kamp_fade.lua. No
# VapourSynth, which embeds an unbundleable Python.framework.
clone https://github.com/mpv-player/mpv.git "$MPV_TAG" mpv
(
  cd "$SRC/mpv"
  meson setup build \
    --buildtype=release --wrap-mode=nodownload \
    -Dc_args="$CFLAGS" -Dc_link_args="$LDFLAGS" \
    -Dcpp_args="$CFLAGS" -Dcpp_link_args="$LDFLAGS" \
    -Dvapoursynth=disabled \
    -Djavascript=disabled \
    -Dlua=enabled \
    -Dlibbluray=disabled \
    -Ddvdnav=disabled \
    -Dcdda=disabled \
    -Ddrm=disabled \
    -Dwayland=disabled \
    -Dx11=disabled \
    -Dsdl2-audio=disabled \
    -Dsdl2-video=disabled \
    -Dsdl2-gamepad=disabled \
    -Dopenal=disabled \
    -Djack=disabled \
    -Dpulse=disabled \
    -Dalsa=disabled \
    -Dvulkan=disabled \
    -Dshaderc=disabled \
    -Dpipewire=disabled \
    -Dcocoa=disabled
  ninja -C build
  cp build/mpv "$OUT/mpv"
  chmod +x "$OUT/mpv"
)

step "Checking linkage"
# Every dependency must be ours or the system's. Anything else (Homebrew's
# /usr/local or /opt/homebrew, a MacPorts /opt/local) would be bundled from
# the runner image, at that image's minos and with its transitive deps.
BAD=$(
  for f in "$OUT/mpv" "$DEPS"/lib/*.dylib; do
    [ -L "$f" ] && continue
    otool -L "$f" | tail -n +2 | awk '{print $1}' \
      | grep -vE "^($DEPS/|/usr/lib/|/System/)" \
      | sed "s|^|$(basename "$f"): |" || true
  done
)
if [ -n "$BAD" ]; then
  echo "$BAD" >&2
  echo "error: linked outside $DEPS and the system (see above)" >&2
  exit 1
fi
echo "OK: mpv and every library link only $DEPS and the system"
echo "→ $(file "$OUT/mpv")"
otool -L "$OUT/mpv"
echo "→ dylibbundler: $DEPS/bin/dylibbundler"
