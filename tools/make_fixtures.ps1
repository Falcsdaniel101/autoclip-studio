param([string]$Out = "$PSScriptRoot\..\tests\fixtures")
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$null = New-Item -ItemType Directory -Force "$Out\Videos", "$Out\Horizontal", "$Out\_wav"

$en = @(
  'Nobody told you this. <break time="1400ms"/> High blood sugar starts long before the diagnosis.',
  'Here is the first sign. <break time="1800ms"/> You feel tired after every single meal.',
  'The second sign is simple. <break time="900ms"/> Uh <break time="1200ms"/> you are always thirsty.',
  'Most people ignore it. <break time="2000ms"/> That is a big mistake.',
  'So what can you do today? <break time="1500ms"/> Walk for ten minutes after eating.',
  'Follow for part two. <break time="1000ms"/> See you there.'
)
$pt = @(
  'Ninguem te contou isso. <break time="1500ms"/> O acucar alto comeca antes do diagnostico.',
  'Faca uma caminhada curta. <break time="1700ms"/> Dez minutos depois de comer ja ajuda.'
)

function Speak($voice, $text, $wav) {
  $s = New-Object System.Speech.Synthesis.SpeechSynthesizer
  $s.SelectVoice($voice)
  $s.SetOutputToWaveFile($wav)
  $lang = if ($voice -like '*Maria*') { 'pt-BR' } else { 'en-US' }
  $s.SpeakSsml("<speak version=""1.0"" xmlns=""http://www.w3.org/2001/10/synthesis"" xml:lang=""$lang""><break time=""700ms""/>$text<break time=""900ms""/></speak>")
  $s.Dispose()
}

function Mux($wav, $mp4, $size, $hue) {
  $dur = [double](& ffprobe -v error -show_entries format=duration -of csv=p=0 $wav)
  & ffmpeg -hide_banner -loglevel error -y -f lavfi -i "testsrc2=size=${size}:rate=30,hue=h=$hue" -i $wav `
    -t $dur -c:v libx264 -preset veryfast -pix_fmt yuv420p -c:a aac -b:a 128k -ar 48000 -shortest $mp4
}

for ($i = 0; $i -lt $en.Count; $i++) {
  $n = '{0:D2}' -f ($i + 1)
  Speak 'Microsoft Zira Desktop' $en[$i] "$Out\_wav\en$n.wav"
  Mux "$Out\_wav\en$n.wav" "$Out\Videos\$n.mp4" '1080x1920' ($i * 50)
}
for ($i = 0; $i -lt $pt.Count; $i++) {
  $n = '{0:D2}' -f ($i + 1)
  Speak 'Microsoft Maria Desktop' $pt[$i] "$Out\_wav\pt$n.wav"
  Mux "$Out\_wav\pt$n.wav" "$Out\Horizontal\take$($i + 1).mp4" '1920x1080' ($i * 90 + 30)
}
Remove-Item -Recurse -Force "$Out\_wav"
Get-ChildItem -Recurse $Out -Filter *.mp4 | ForEach-Object { '{0}  {1:N0} KB' -f $_.FullName, ($_.Length / 1KB) }
