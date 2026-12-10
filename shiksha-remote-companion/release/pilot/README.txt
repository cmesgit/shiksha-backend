SHIKSHA COMPANION @VERSION@ - PILOT BUILD (UNSIGNED)
================================================

For a small, invited pilot on Windows 10/11 (64-bit) only. Not for general release.

This build is NOT code-signed:
  * Windows may say "Windows protected your PC". Click "More info", then "Run anyway".
  * On PCs with Smart App Control turned ON, Windows blocks unsigned programs
    outright and offers no "Run anyway". Those PCs cannot run this build.
  * Some antivirus products may quarantine it.
  Check the files against SHA256SUMS.txt before running them.

FIRST TIME ON A COMPUTER
  1. Unzip this folder somewhere permanent, e.g. Documents\Shiksha Companion.
     Keep all files together: the companion will not offer remote control
     without shiksha-companion-watchdog.exe next to it.
  2. Double-click "Pair this computer.cmd". It shows a code. On a browser
     signed in to Shiksha, open Settings > Devices and enter it. A window on
     this computer then asks you to confirm: check the phrase matches, and
     click Allow. It says "Paired." and stops; press a key to close it.

EACH CLASS
  Double-click "Start Shiksha Companion.cmd" and leave its window open.
  (If it says the computer is not paired, run "Pair this computer.cmd" first.)
  Nothing is shared until you choose to share in the class, and nobody can
  control this computer unless you allow it, each time.

STOPPING CONTROL
  * Press Ctrl+Alt+Shift+F12, or
  * move your own mouse or press a key, or
  * click Stop on the "being controlled" bar.

SETUP NOTE FOR THE PILOT ORGANISER
  Remote control needs trust-key.txt next to the .cmd files: one line, the
  production server's control public key, from
      python manage.py print_control_public_key
  on the production backend. Without it the companion can share its screen
  but refuses every control request. The feature switches in GlobalSettings
  (collaboration_bindings_enabled, collaboration_control_enabled) must also be
  on, ideally for the pilot accounts only.
