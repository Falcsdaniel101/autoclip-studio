param([string]$Out = "$PSScriptRoot\..\tests\fixtures\avatars")
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech

$avatars = @(
  @{ Name = 'Avatar1'; Voice = 'Microsoft Maria Desktop'; Lang = 'pt-BR'; Size = '1080x1920'; Names = @('01', '02', '03'); Lines = @(
    'Você sabia disso? <break time="1300ms"/> O sono ruim aumenta a fome.',
    'Quando você dorme pouco <break time="1600ms"/> o corpo pede mais açúcar.',
    'Tente dormir oito horas. <break time="1100ms"/> Seu corpo agradece.') },
  @{ Name = 'Avatar2'; Voice = 'Microsoft Zira Desktop'; Lang = 'en-US'; Size = '1080x1920'; Names = @('01', '02', '03'); Lines = @(
    'Stop scrolling for a second. <break time="1400ms"/> This tip saves you money.',
    'Cook your meals on Sunday. <break time="1700ms"/> You will spend half as much.',
    'Save this video <break time="1200ms"/> and share it with a friend.') },
  @{ Name = 'Avatar3'; Voice = 'Microsoft Maria Desktop'; Lang = 'pt-BR'; Size = '1920x1080'; Names = @('take1', 'take2', 'take3'); Lines = @(
    'Hoje eu vou te mostrar três erros. <break time="1500ms"/> Presta atenção.',
    'O primeiro erro é não beber água. <break time="1300ms"/> Beba logo cedo.',
    'O segundo é pular o café da manhã. <break time="1600ms"/> Não faça isso.') },
  @{ Name = 'Avatar4'; Voice = 'Microsoft Zira Desktop'; Lang = 'en-US'; Size = '1920x1080'; Names = @('a', 'b', 'c'); Lines = @(
    'Here is a quick productivity trick. <break time="1500ms"/> It takes two minutes.',
    'Write down three tasks tonight. <break time="1400ms"/> Only three.',
    'Tomorrow start with the hardest one. <break time="1300ms"/> That is it.') },
  @{ Name = 'Avatar5'; Voice = 'Microsoft Maria Desktop'; Lang = 'pt-BR'; Size = '1080x1920'; Names = @('take1', 'take2', 'take10'); Lines = @(
    'Primeiro take da gravação. <break time="1200ms"/> Começando agora.',
    'Segundo take vem logo depois. <break time="1500ms"/> Na ordem certa.',
    'Este é o décimo take. <break time="1300ms"/> Ele precisa ser o último.') }
)

$wavDir = Join-Path $Out '_wav'
$null = New-Item -ItemType Directory -Force $wavDir
$i = 0
foreach ($a in $avatars) {
  $dir = Join-Path $Out $a.Name
  $null = New-Item -ItemType Directory -Force $dir
  for ($k = 0; $k -lt $a.Lines.Count; $k++) {
    $wav = Join-Path $wavDir "$($a.Name)_$k.wav"
    $s = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $s.SelectVoice($a.Voice)
    $s.SetOutputToWaveFile($wav)
    $s.SpeakSsml("<speak version=""1.0"" xmlns=""http://www.w3.org/2001/10/synthesis"" xml:lang=""$($a.Lang)""><break time=""800ms""/>$($a.Lines[$k])<break time=""1000ms""/></speak>")
    $s.Dispose()
    $dur = [double](& ffprobe -v error -show_entries format=duration -of csv=p=0 $wav)
    $hue = ($i * 37 + $k * 60) % 360
    $mp4 = Join-Path $dir "$($a.Names[$k]).mp4"
    & ffmpeg -hide_banner -loglevel error -y -f lavfi -i "testsrc2=size=$($a.Size):rate=30,hue=h=$hue" -i $wav `
      -t $dur -c:v libx264 -preset veryfast -pix_fmt yuv420p -c:a aac -b:a 128k -ar 48000 -shortest $mp4
  }
  $i++
}
Remove-Item -Recurse -Force $wavDir
Get-ChildItem -Recurse $Out -Filter *.mp4 | ForEach-Object {
  $d = & ffprobe -v error -show_entries format=duration -of csv=p=0 $_.FullName
  '{0}\{1}  {2:N2}s' -f $_.Directory.Name, $_.Name, [double]$d
}
