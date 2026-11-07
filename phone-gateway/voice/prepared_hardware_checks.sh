# Read-only TYH211U/SC2730 admission checks. The controller owns `directory`
# and verifies the unchanged route helper's hash before calling these functions.
codec_isolation_ready() {
 awk '
 /analog part/ {analog=1;next}
 analog && ($1=="0x0070" || $1=="0x00a0") {
  if (NF!=6 || ++seen[$1]!=1) {bad=1;next}
  column=($1=="0x0070" ? 5:6);value=$column
  if (length(value)!=6 || substr(value,1,2)!="0x" || substr(value,3) ~ /[^0-9a-f]/) {bad=1;next}
  number=0
  for (digit=3;digit<=6;digit++)number=number*16+index("0123456789abcdef",substr(value,digit,1))-1
  if ($1=="0x0070")mic=number;else pa=number
 }
 END {
  if (bad || seen["0x0070"]!=1 || seen["0x00a0"]!=1)exit 3
  # These are physical enable bits, not volume gains. Preserve all other bits.
  if (mic%16!=0 || int(pa/64)%2!=0)exit 3
 }' /proc/asound/card0/sprd-codec
}
adc_inputs_ready() {
 adc_inputs=$("$directory/voice_route_control" --get-batch 'Digital ADC In Sel' 'Digital ADC1 In Sel') || return 3
 [ "$adc_inputs" = 'Digital ADC In Sel ADC
Digital ADC1 In Sel ADC' ]
}
prepared_hardware_ready() {
 codec_isolation_ready && adc_inputs_ready
}
