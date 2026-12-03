$ErrorActionPreference = "Stop"

$rootCertificatePath = Join-Path $env:APPDATA "Caddy\pki\authorities\local\root.crt"
$outputDirectory = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "instance\https"
$profilePath = Join-Path $outputDirectory "RAIZ-CA-Local.mobileconfig"
$derCertificatePath = Join-Path $outputDirectory "RAIZ-CA-Local.cer"
$fingerprintPath = Join-Path $outputDirectory "RAIZ-CA-Local.sha256"

if (-not (Test-Path -LiteralPath $rootCertificatePath)) {
    throw "No se encontró la CA local de Caddy. Inicia start_erp.cmd una vez y vuelve a ejecutar este archivo."
}

$pem = Get-Content -LiteralPath $rootCertificatePath -Raw
$base64Certificate = ($pem -replace "-----BEGIN CERTIFICATE-----|-----END CERTIFICATE-----|\s", "")
$certificateBytes = [Convert]::FromBase64String($base64Certificate)
$certificate = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($certificateBytes)
$sha256 = [System.Security.Cryptography.SHA256]::Create()
try {
    $fingerprint = [BitConverter]::ToString($sha256.ComputeHash($certificateBytes)).Replace("-", "")
} finally {
    $sha256.Dispose()
}
$certificatePayloadId = [guid]::NewGuid().ToString().ToUpperInvariant()
$profilePayloadId = [guid]::NewGuid().ToString().ToUpperInvariant()

$mobileConfig = @"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>PayloadContent</key>
  <array>
    <dict>
      <key>PayloadCertificateFileName</key><string>RAIZ-CA-Local.cer</string>
      <key>PayloadContent</key><data>$base64Certificate</data>
      <key>PayloadDescription</key><string>Certificado raíz local para el acceso HTTPS de RAÍZ en la Wi-Fi de Jardines de la Costa.</string>
      <key>PayloadDisplayName</key><string>RAÍZ HTTPS local</string>
      <key>PayloadIdentifier</key><string>com.jardines.raiz.localhttps.ca</string>
      <key>PayloadType</key><string>com.apple.security.root</string>
      <key>PayloadUUID</key><string>$certificatePayloadId</string>
      <key>PayloadVersion</key><integer>1</integer>
    </dict>
  </array>
  <key>PayloadDisplayName</key><string>RAÍZ HTTPS local</string>
  <key>PayloadIdentifier</key><string>com.jardines.raiz.localhttps</string>
  <key>PayloadRemovalDisallowed</key><false/>
  <key>PayloadType</key><string>Configuration</string>
  <key>PayloadUUID</key><string>$profilePayloadId</string>
  <key>PayloadVersion</key><integer>1</integer>
</dict>
</plist>
"@

New-Item -ItemType Directory -Force -Path $outputDirectory | Out-Null
[System.IO.File]::WriteAllText($profilePath, $mobileConfig, [System.Text.UTF8Encoding]::new($false))
[System.IO.File]::WriteAllBytes($derCertificatePath, $certificate.RawData)
[System.IO.File]::WriteAllText($fingerprintPath, "$fingerprint`r`n", [System.Text.UTF8Encoding]::new($false))
Write-Output "Perfil creado: $profilePath"
Write-Output "Certificado Windows: $derCertificatePath"
Write-Output "Huella SHA-256 de la CA: $fingerprint"
Write-Output "La CA no contiene la clave privada del servidor."
