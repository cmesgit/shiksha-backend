#!/usr/bin/env bash
# Authenticode-sign a Windows installer IN PLACE. Exit 0 = signed, 1 = no
# certificate configured (the caller ships it as an unsigned pilot build),
# anything else = a real failure.
#
# The certificate is the OWNER's to buy (it proves the company's identity).
# Configure ONE of these, then nothing else changes:
#
#  A) Azure Trusted Signing (about $10/month):
#       SIGN_MODE=azure  AZURE_TS_ENDPOINT=https://<region>.codesigning.azure.net
#       AZURE_TS_ACCOUNT=<account>  AZURE_TS_PROFILE=<certificate profile>
#     uses `jsign` (https://ebourg.github.io/jsign/) with an Azure access token
#     from `az account get-access-token --resource https://codesigning.azure.net`.
#
#  B) A certificate from a CA, as a .pfx (EV/OV, $200-400/year):
#       SIGN_MODE=pfx  SIGN_PFX=/path/cert.pfx  SIGN_PFX_PASS_FILE=/path/pass.txt
#     uses `osslsigncode`.
#
# Both RFC 3161-timestamp the signature, so it stays valid after the
# certificate expires.
set -euo pipefail
f=${1:?installer path}
TS=${SIGN_TIMESTAMP_URL:-http://timestamp.digicert.com}
case "${SIGN_MODE:-}" in
  "") echo "no code-signing certificate configured (SIGN_MODE unset)" >&2; exit 1 ;;
  azure)
    token=$(az account get-access-token --resource https://codesigning.azure.net --query accessToken -o tsv)
    jsign --storetype TRUSTEDSIGNING --keystore "${AZURE_TS_ENDPOINT#https://}" \
          --storepass "$token" --alias "$AZURE_TS_ACCOUNT/$AZURE_TS_PROFILE" \
          --tsaurl "$TS" --tsmode RFC3161 "$f"
    ;;
  pfx)
    tmp="$f.signing"
    osslsigncode sign -pkcs12 "$SIGN_PFX" -readpass "$SIGN_PFX_PASS_FILE" \
      -n "Shiksha Remote Companion" -h sha256 -ts "$TS" -in "$f" -out "$tmp"
    mv "$tmp" "$f"
    ;;
  *) echo "unknown SIGN_MODE=$SIGN_MODE" >&2; exit 2 ;;
esac
echo "signed: $f" >&2
