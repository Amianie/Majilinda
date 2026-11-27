/*
 * MajiLinda sensor node - ESP32 + SIM800L (2G GPRS), solar powered.
 *
 * Measures pipe pressure (and optionally pH / turbidity / TDS), keeps readings
 * in RTC memory while asleep, and every UPLOAD_EVERY wake-ups posts them as a
 * tiny text batch (~25 bytes per reading) to the MajiLinda server:
 *
 *     POST /api/readings   X-Device-Key: <key>   Content-Type: text/plain
 *     1764240000 p=2.31 turb=0.8 tds=410 ph=7.12 bat=3.95
 *
 * If the upload fails (no 2G coverage), readings stay buffered and are retried
 * at the next upload - nothing is lost until the buffer is full.
 *
 * Libraries: TinyGSM (Volodymyr Shymanskyy).  Board: "ESP32 Dev Module".
 * Wiring (adjust pins below):
 *   Pressure transducer 0.5-4.5 V, 0-10 bar  -> divider 10k/20k -> GPIO34
 *   DFRobot turbidity (SEN0189) analog       -> divider -> GPIO35
 *   DFRobot Gravity TDS (SEN0244)             -> GPIO32
 *   DFRobot Gravity pH (SEN0161-V2)           -> GPIO33   (optional; needs monthly calibration)
 *   Battery via 100k/100k divider             -> GPIO39
 *   SIM800L TX/RX -> GPIO26/27, PWRKEY via transistor -> GPIO4
 */
#define TINY_GSM_MODEM_SIM800
#define TINY_GSM_RX_BUFFER 512
#include <TinyGsmClient.h>
#include <time.h>
#include <sys/time.h>

// ------------------------------------------------------------------ settings
const char APN[]        = "safaricom";        // Safaricom; Airtel: "internet"
const char SERVER[]     = "majilinda.example.org";
const int  PORT         = 80;                 // SIM800 TLS is unreliable; use a VPN/reverse proxy
const char DEVICE_KEY[] = "PASTE-DEVICE-KEY"; // from `python -m majilinda.demo` or service.register_device
const bool HAS_QUALITY  = false;              // true for water-quality nodes

const uint32_t SLEEP_SECONDS = 900;           // measure every 15 min
const int      UPLOAD_EVERY  = 4;             // upload every hour (saves airtime & battery)
const int      BUF_MAX       = 96;            // 24 h of readings if offline

const int PIN_PRESSURE = 34, PIN_TURB = 35, PIN_TDS = 32, PIN_PH = 33, PIN_BAT = 39;
const int PIN_MODEM_RX = 26, PIN_MODEM_TX = 27, PIN_MODEM_PWR = 4;

const float DIVIDER = 1.5f;                   // 10k/20k divider: sensor V = pin V * 1.5
const float PH_OFFSET = 0.0f;                 // from 2-point calibration (pH 7 / pH 4 buffers)

// ------------------------------------------------------------- RTC storage
struct Reading { uint32_t ts; float p, turb, tds, ph; };
RTC_DATA_ATTR Reading buf[BUF_MAX];
RTC_DATA_ATTR int  bufCount = 0;
RTC_DATA_ATTR int  wakeCount = 0;
RTC_DATA_ATTR bool timeValid = false;

HardwareSerial SerialAT(1);
TinyGsm modem(SerialAT);
TinyGsmClient client(modem);

// ----------------------------------------------------------------- sensing
float readVolts(int pin, int samples = 32) {
  uint32_t mv = 0;
  for (int i = 0; i < samples; i++) { mv += analogReadMilliVolts(pin); delay(5); }
  return (mv / (float)samples) / 1000.0f;
}

float median5(float (*fn)()) {
  float v[5];
  for (int i = 0; i < 5; i++) { v[i] = fn(); delay(200); }
  for (int i = 0; i < 4; i++) for (int j = i + 1; j < 5; j++) if (v[j] < v[i]) { float t = v[i]; v[i] = v[j]; v[j] = t; }
  return v[2];
}

float pressureBar() {   // 0.5 V = 0 bar, 4.5 V = 10 bar
  float v = readVolts(PIN_PRESSURE) * DIVIDER;
  return max(0.0f, (v - 0.5f) * 10.0f / 4.0f);
}

// SEN0189 datasheet curve (valid 2.5-4.2 V). It is coarse: good for spotting
// gross contamination (tens of NTU), not for the 1-5 NTU range - verify
// borderline values with a turbidity tube and send them by SMS (PIMA ...).
float turbidityNtu() {
  float v = constrain(readVolts(PIN_TURB) * DIVIDER, 2.5f, 4.2f);
  return max(0.0f, -1120.4f * v * v + 5742.3f * v - 4352.9f);
}

float tdsMgl(float tempC = 27.0f) {   // Mombasa water ~27 C
  float v = readVolts(PIN_TDS);
  float comp = v / (1.0f + 0.02f * (tempC - 25.0f));
  return (133.42f * comp * comp * comp - 255.86f * comp * comp + 857.39f * comp) * 0.5f;
}

float phValue() { return 3.5f * readVolts(PIN_PH) * DIVIDER + PH_OFFSET; }

float batteryV() { return readVolts(PIN_BAT) * 2.0f; }

// ------------------------------------------------------------------ modem
bool modemUp() {
  pinMode(PIN_MODEM_PWR, OUTPUT);
  digitalWrite(PIN_MODEM_PWR, LOW); delay(1100); digitalWrite(PIN_MODEM_PWR, HIGH);
  SerialAT.begin(9600, SERIAL_8N1, PIN_MODEM_RX, PIN_MODEM_TX);
  delay(3000);
  if (!modem.restart()) return false;
  if (!modem.waitForNetwork(60000L)) return false;
  return modem.gprsConnect(APN, "", "");
}

bool upload() {
  String body;
  body.reserve(bufCount * 48);
  for (int i = 0; i < bufCount; i++) {
    Reading &r = buf[i];
    body += String(timeValid ? r.ts : 0) + " p=" + String(r.p, 2);
    if (HAS_QUALITY) body += " turb=" + String(r.turb, 1) + " tds=" + String(r.tds, 0) + " ph=" + String(r.ph, 2);
    body += "\n";
  }
  body += "0 bat=" + String(batteryV(), 2) + "\n";

  if (!client.connect(SERVER, PORT)) return false;
  client.print(String("POST /api/readings HTTP/1.1\r\nHost: ") + SERVER +
               "\r\nX-Device-Key: " + DEVICE_KEY +
               "\r\nContent-Type: text/plain\r\nConnection: close\r\nContent-Length: " + body.length() +
               "\r\n\r\n" + body);
  uint32_t t0 = millis();
  String resp;
  while (client.connected() && millis() - t0 < 15000) {
    while (client.available()) resp += (char)client.read();
  }
  client.stop();
  bool ok = resp.startsWith("HTTP/1.1 200") || resp.startsWith("HTTP/1.0 200");
  // the server returns {"server_time": ...} - use it to set the clock
  int k = resp.indexOf("\"server_time\": ");
  if (ok && k > 0) {
    struct timeval tv = { (time_t)resp.substring(k + 15).toInt(), 0 };
    settimeofday(&tv, nullptr);
    timeValid = true;
  }
  return ok;
}

// ------------------------------------------------------------------- main
void setup() {
  Serial.begin(115200);
  analogSetAttenuation(ADC_11db);

  Reading r = {};
  r.ts = (uint32_t)time(nullptr);
  r.p = median5(pressureBar);
  if (HAS_QUALITY) { r.turb = turbidityNtu(); r.tds = tdsMgl(); r.ph = phValue(); }
  if (bufCount >= BUF_MAX) {                       // drop oldest
    memmove(buf, buf + 1, sizeof(Reading) * (BUF_MAX - 1));
    bufCount--;
  }
  buf[bufCount++] = r;
  Serial.printf("p=%.2f bar  buffered=%d\n", r.p, bufCount);

  // Upload on schedule, or immediately on a sudden pressure drop (possible burst)
  bool sudden = bufCount >= 2 && (buf[bufCount - 2].p - r.p) > 0.5f;
  if (++wakeCount >= UPLOAD_EVERY || sudden || !timeValid) {
    if (modemUp() && upload()) { bufCount = 0; wakeCount = 0; Serial.println("uploaded"); }
    modem.gprsDisconnect();
    modem.poweroff();
  }
  esp_sleep_enable_timer_wakeup((uint64_t)SLEEP_SECONDS * 1000000ULL);
  esp_deep_sleep_start();
}

void loop() {}
