#!/bin/bash -e
THISDIR="$(cd -P "$(dirname "$0")" && pwd)"
# Read .bits-pkginfo, never run it (a reused tarball's): OP, PP, PH, PKG_DIR as
# KEY=value or KEY="value"; PP may be ${PKGPATH:-<path>}. Other lines are skipped.
while IFS= read -r _line || [ -n "$_line" ]; do
  _key=${_line%%=*}; _val=${_line#*=}
  case "$_key" in OP|PP|PH|PKG_DIR) ;; *) [ -n "$_line" ] && echo "relocate-me.sh: skipping '$_line' in .bits-pkginfo" >&2; continue ;; esac
  _val=${_val#\"}; _val=${_val%\"}
  if [ "$_key" = PP ] && [ "${_val#\$\{PKGPATH:-}" != "$_val" ] && [ "${_val%\}}" != "$_val" ]; then
    _val=${_val#\$\{PKGPATH:-}; _val=${PKGPATH:-${_val%\}}}
  fi
  case "$_val" in *'$'*|*'`'*) echo "relocate-me.sh: refusing '$_line' in .bits-pkginfo" >&2; exit 1 ;; esac
  printf -v "$_key" '%s' "$_val"
done < "${THISDIR}/etc/profile.d/.bits-pkginfo"
# Default INSTALL_BASE to where the package is unpacked (THISDIR minus the
# arch/pkg/ver suffix) — correct for a local install. A caller that stages the
# tree in a temp dir but wants the files to reference their FINAL location (the
# CI CVMFS publish, which unpacks to a scratch dir but must bake the CVMFS path)
# exports INSTALL_BASE explicitly; honour it instead of the scratch path.
INSTALL_BASE="${INSTALL_BASE:-$(echo "$THISDIR" | sed "s|/$PP$||")}"
if [[ -s ${THISDIR}/etc/profile.d/.bits-relocate ]] ; then
  # R1 FIX: use 'while IFS= read -r' instead of 'for f in $(cat …)' so that
  # filenames containing spaces, tabs, or glob characters are handled correctly.
  # Local install keeps the arch/pkg/ver ($PP) suffix — the package lives at
  # INSTALL_BASE/$PP — so only the …/INSTALLROOT/$PH prefix is rewritten. A caller
  # deploying to a layout that does NOT preserve $PP (the CI CVMFS publish: content
  # goes to <pkg_path> directly, no arch/pkg/ver wrapper) sets
  # BITS_RELOCATE_STRIP_PP=1 so the full …/INSTALLROOT/$PH/$PP prefix collapses to
  # INSTALL_BASE and the paths don't gain a doubled $PP.
  # The staging prefixes are first reduced to PKG_DIR and PKG_DIR then replaced
  # once, so an INSTALL_BASE that contains PKG_DIR is not rewritten again.
  _pp_strip=""
  [ -n "${BITS_RELOCATE_STRIP_PP:-}" ] && _pp_strip="s|${PKG_DIR}/INSTALLROOT/$PH/$PP|${PKG_DIR}|g;"
  while IFS= read -r f; do
    [[ -z "$f" ]] && continue
    case "/$f/" in //*|*/../*) echo "relocate-me.sh: refusing '$f' in .bits-relocate" >&2; exit 1 ;; esac
    _d=${f%/*}; [ "$_d" = "$f" ] && _d=.
    case "$(cd -P "${THISDIR}/$_d" 2>/dev/null && pwd)/" in   # nor through a link
      "$THISDIR"/*) ;; *) echo "relocate-me.sh: refusing '$f' in .bits-relocate" >&2; exit 1 ;; esac
    [ -L "${THISDIR}/$f" ] && continue   # a link: its target, if in the package, is listed itself
    sed -i.unrelocated -e "${_pp_strip}s|${PKG_DIR}/INSTALLROOT/$PH|${PKG_DIR}|g;s|${PKG_DIR}|$INSTALL_BASE|g" "${THISDIR}/$f"
    rm -f "${THISDIR}/${f}.unrelocated"
  done < "${THISDIR}/etc/profile.d/.bits-relocate"
fi
# R2 FIX: keep $INSTALL_BASE inside double quotes so it is not subject to
# word-splitting; escape the literal quotes in the sed replacement string.
sed -i.unrelocated -e "s|^PKG_DIR=.*|PKG_DIR=\"${INSTALL_BASE}\"|" "$THISDIR/etc/profile.d/.bits-pkginfo"
rm -f "$THISDIR/etc/profile.d/.bits-pkginfo.unrelocated"

case "$PKGNAME" in
    defaults-*)
    ;;
    *)
    if [ -f "$WORK_DIR/$PP/etc/profile.d/post-relocate.sh" ]
    then
      export PP
      # MODULES_STAGING: when set by the caller (e.g. the CI pipeline), post-relocate.sh
      # should write module files to this directory instead of the live CVMFS path.
      # When unset (direct command-line use), post-relocate.sh falls back to its own
      # default path — full backward compatibility is preserved.
      export MODULES_STAGING
      bash -ex "$WORK_DIR/$PP/etc/profile.d/post-relocate.sh"
    fi
    ;;
esac
