# 生成 C-8 听音探针的内置语音样本（离线，用 Windows 自带的 System.Speech TTS）。
# 只在开发机上运行一次，把生成的 probe_482.wav 提交进仓库；运行时不调用 TTS。
# 用法：pwsh -File scripts/make_probe_audio.ps1
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Speech

$root = Split-Path -Parent $PSScriptRoot
$output = Join-Path $root "src\lecture_analyzer\llm\assets\probe_482.wav"
$outDir = Split-Path -Parent $output
if (!(Test-Path $outDir)) { New-Item -ItemType Directory -Path $outDir | Out-Null }

$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voice = $synth.GetInstalledVoices() |
        Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -like "zh-*" } |
        Select-Object -First 1
    if (-not $voice) {
        throw "未找到中文 TTS 语音（zh-CN 等），无法生成 probe_482.wav；探针会退回静音样本并标为 transport_only。"
    }
    $synth.SelectVoice($voice.VoiceInfo.Name)
    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
        16000,
        [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono
    )
    $synth.SetOutputToWaveFile($output, $format)
    $synth.Speak("四、八、二")
    $synth.SetOutputToNull()
    Write-Output "已生成 $output（语音：$($voice.VoiceInfo.Name)）"
}
finally {
    $synth.Dispose()
}
