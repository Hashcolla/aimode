{ lib, runCommand, makeWrapper, python3, kbd, mkpasswd, ntfs3g, pciutils, util-linux }:

let
  source = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../aimode
      (lib.fileset.fileFilter (f: f.hasExt "py") ../aimode_app)
      ./desktop
      ./desktop.nix
      ./module.nix
      ./package.nix
    ];
  };
in
runCommand "aimode"
  {
    nativeBuildInputs = [ makeWrapper ];
    passthru = { inherit source; };
    meta = { description = "Control a Linux computer by asking"; mainProgram = "aimode"; };
  }
  ''
    mkdir -p $out/bin
    makeWrapper ${python3.interpreter} $out/bin/aimode \
      --add-flags "-B ${source}/aimode" \
      --suffix PATH : ${lib.makeBinPath [ kbd mkpasswd ntfs3g pciutils util-linux ]}
  ''
