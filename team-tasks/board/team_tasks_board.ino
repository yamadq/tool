// チームタスク ESP32-C6-Touch-LCD-1.47 用スケッチ
// サーバーからタスク一覧を取得して表示し、タッチで状態を進めます。
//
// 必要なライブラリ（Arduino IDE のライブラリマネージャで導入）:
//   - Arduino_GFX_Library（JD9853 対応版）
// ボード設定: ESP32C6 Dev Module / USB CDC On Boot: Enabled
//
// 注意: 実機未確認のスケッチです。ピン・タッチ読み取りは
// Waveshare ESP32-C6-Touch-LCD-1.47 の公開仕様に基づいています。

#include <WiFi.h>
#include <HTTPClient.h>
#include <Wire.h>
#include <Arduino_GFX_Library.h>

// ===== 設定（ここを書き換えてください）=====
const char* WIFI_SSID = "your-ssid";
const char* WIFI_PASS = "your-password";
const char* SERVER = "https://example.ts.net";  // サーバーのURL（公開URL）
const char* TEAM_TOKEN = "CHANGE_ME";  // チームの合言葉（サーバーの認証用）
// =============================================

// 画面 JD9853 (SPI): SCK=1 MOSI=2 CS=14 DC=15 RST=22 BL=23
Arduino_DataBus* bus = new Arduino_ESP32SPI(15 /*DC*/, 14 /*CS*/, 1 /*SCK*/, 2 /*MOSI*/);
Arduino_GFX* gfx = new Arduino_JD9853(bus, 22 /*RST*/, 0 /*rotation*/, true /*IPS*/,
                                      172, 320, 34 /*col offset*/, 0, 34, 0);

// タッチ AXS5106L (I2C): SDA=18 SCL=19 RST=20 INT=21, アドレス 0x63
#define TP_ADDR 0x63
#define TP_SDA 18
#define TP_SCL 19
#define TP_RST 20

struct Task {
  String id;
  String status;  // todo / doing / done
  uint16_t color;
  String assignee;
  String title;
};
const int MAX_TASKS = 12;
Task tasks[MAX_TASKS];
int taskCount = 0;
unsigned long lastFetch = 0;
const int ROW_H = 44;
const int TOP = 28;

uint16_t hexColor(const String& h) {
  if (h.length() < 7) return 0x8410;
  long v = strtol(h.substring(1).c_str(), nullptr, 16);
  uint8_t r = (v >> 16) & 0xFF, g = (v >> 8) & 0xFF, b = v & 0xFF;
  return gfx->color565(r, g, b);
}

String statusLabel(const String& s) {
  if (s == "doing") return "DOING";
  if (s == "done") return "DONE";
  return "TODO";
}

void draw() {
  gfx->fillScreen(0x1082);
  gfx->setTextColor(0xFFFF);
  gfx->setTextSize(2);
  gfx->setCursor(8, 4);
  gfx->print("TEAM TASKS");
  for (int i = 0; i < taskCount; i++) {
    int y = TOP + i * ROW_H;
    if (y + ROW_H > 320) break;
    gfx->fillRect(0, y, 6, ROW_H - 4, tasks[i].color);
    gfx->setTextSize(1);
    gfx->setTextColor(tasks[i].status == "doing" ? 0xFD20 : 0xAD55);
    gfx->setCursor(12, y + 2);
    gfx->print(statusLabel(tasks[i].status));
    gfx->print("  ");
    gfx->print(tasks[i].assignee);
    gfx->setTextSize(2);
    gfx->setTextColor(tasks[i].status == "done" ? 0x8410 : 0xFFFF);
    gfx->setCursor(12, y + 16);
    String t = tasks[i].title;
    if (t.length() > 13) t = t.substring(0, 13);
    gfx->print(t);
  }
  if (taskCount == 0) {
    gfx->setTextSize(1);
    gfx->setCursor(12, TOP + 8);
    gfx->print("no tasks / connecting...");
  }
}

bool fetchTasks() {
  HTTPClient http;
  http.begin(String(SERVER) + "/api/board.txt");
  http.addHeader("X-Team-Token", TEAM_TOKEN);
  http.setTimeout(4000);
  int code = http.GET();
  if (code != 200) { http.end(); return false; }
  String body = http.getString();
  http.end();
  taskCount = 0;
  int start = 0;
  while (start < (int)body.length() && taskCount < MAX_TASKS) {
    int nl = body.indexOf('\n', start);
    if (nl < 0) nl = body.length();
    String line = body.substring(start, nl);
    start = nl + 1;
    if (line.length() < 5) continue;
    // id|status|color|assignee|title
    int p1 = line.indexOf('|');
    int p2 = line.indexOf('|', p1 + 1);
    int p3 = line.indexOf('|', p2 + 1);
    int p4 = line.indexOf('|', p3 + 1);
    if (p4 < 0) continue;
    tasks[taskCount].id = line.substring(0, p1);
    tasks[taskCount].status = line.substring(p1 + 1, p2);
    tasks[taskCount].color = hexColor(line.substring(p2 + 1, p3));
    tasks[taskCount].assignee = line.substring(p3 + 1, p4);
    tasks[taskCount].title = line.substring(p4 + 1);
    taskCount++;
  }
  return true;
}

void cycleTask(const String& id) {
  HTTPClient http;
  http.begin(String(SERVER) + "/api/tasks/" + id + "/cycle");
  http.addHeader("X-Team-Token", TEAM_TOKEN);
  http.addHeader("Content-Type", "application/json");
  http.POST("{}");
  http.end();
}

// AXS5106L: レジスタ 0x01 から読むとタッチ点数と座標が返る形式
bool readTouch(int& x, int& y) {
  Wire.beginTransmission(TP_ADDR);
  Wire.write(0x01);
  if (Wire.endTransmission() != 0) return false;
  if (Wire.requestFrom(TP_ADDR, 6) != 6) return false;
  uint8_t buf[6];
  for (int i = 0; i < 6; i++) buf[i] = Wire.read();
  if ((buf[0] & 0x0F) == 0) return false;  // タッチなし
  x = ((buf[1] & 0x0F) << 8) | buf[2];
  y = ((buf[3] & 0x0F) << 8) | buf[4];
  return true;
}

void setup() {
  Serial.begin(115200);
  pinMode(TP_RST, OUTPUT);
  digitalWrite(TP_RST, LOW); delay(20);
  digitalWrite(TP_RST, HIGH); delay(50);
  Wire.begin(TP_SDA, TP_SCL);
  gfx->begin();
  pinMode(23, OUTPUT);
  digitalWrite(23, HIGH);  // バックライト
  draw();
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  while (WiFi.status() != WL_CONNECTED) delay(300);
  if (fetchTasks()) draw();
  lastFetch = millis();
}

void loop() {
  static bool wasTouched = false;
  int x, y;
  bool touched = readTouch(x, y);
  if (touched && !wasTouched) {
    int idx = (y - TOP) / ROW_H;
    if (y >= TOP && idx >= 0 && idx < taskCount) {
      cycleTask(tasks[idx].id);
      if (fetchTasks()) draw();
      lastFetch = millis();
    }
  }
  wasTouched = touched;
  if (millis() - lastFetch > 5000) {
    lastFetch = millis();
    if (fetchTasks()) draw();
  }
  delay(30);
}
