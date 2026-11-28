// Arduino Uno — Dino game on a 128x64 SSD1306 OLED, one button.
//
// Wiring
//   OLED   VCC -> 5V    GND -> GND    SDA -> A4    SCL -> A5
//   Button D2  -> button leg 1.l       GND -> leg 2.l   (INPUT_PULLUP, press = LOW)
//
// No libraries beyond the AVR core's Wire. The SSD1306 is a plain I2C device
// at 0x3C, so this sketch talks to it directly: 0x00 starts a command stream,
// 0x40 starts display data. The AVR Wire buffer holds 32 bytes, so the 1024-byte
// frame goes out in 30-byte transactions after the panel is put into horizontal
// addressing mode over the full window.
//
// Frame rate: one full 1024-byte frame every 50 ms. At the default 100 kHz that
// would not fit (a frame alone needs ~92 ms of bus time), so the bus is raised to
// 400 kHz in setup(); that is also what makes the game feel 20 fps on real
// hardware, not just in the emulator.

#include <Wire.h>

#define OLED_ADDR 0x3C
#define SCREEN_W 128
#define SCREEN_H 64
#define PAGES (SCREEN_H / 8)
#define BUTTON_PIN 2

#define GROUND_Y 56
#define DINO_X 12
#define DINO_W 16
#define DINO_H 16
#define FRAME_MS 50

// Physics in quarter pixels so the jump arc does not need floats.
#define SUBPIXEL 4
#define GRAVITY 2
#define JUMP_VELOCITY 17   // apex 16 px, 0.85 s of air at 20 fps

static uint8_t frame[SCREEN_W * PAGES];

// ─── SSD1306 ────────────────────────────────────────────────────────────────

static void oledCmd(uint8_t value) {
  Wire.beginTransmission(OLED_ADDR);
  Wire.write((uint8_t)0x00);
  Wire.write(value);
  Wire.endTransmission();
}

static void oledBegin() {
  Wire.begin();
  Wire.setClock(400000);
  static const uint8_t INIT[] = {
    0xAE,              // display off while configuring
    0xD5, 0x80,        // clock divide / oscillator frequency
    0xA8, 0x3F,        // multiplex ratio 64
    0xD3, 0x00,        // display offset 0
    0x40,              // display start line 0
    0x8D, 0x14,        // charge pump on
    0x20, 0x00,        // horizontal addressing (data wraps across pages)
    0xA1,              // segment re-map: column 0 is the left edge
    0xC8,              // COM scan reversed: page 0 is the top edge
    0xDA, 0x12,        // COM pins
    0x81, 0xCF,        // contrast
    0xD9, 0xF1,        // pre-charge period
    0xDB, 0x40,        // VCOMH deselect level
    0xA4,              // resume from RAM (not "entire display on")
    0xA6,              // normal, not inverted
    0xAF,              // display on
  };
  for (uint8_t i = 0; i < sizeof(INIT); i++) oledCmd(INIT[i]);
}

static void oledFlush() {
  oledCmd(0x21); oledCmd(0x00); oledCmd(SCREEN_W - 1);
  oledCmd(0x22); oledCmd(0x00); oledCmd(PAGES - 1);
  for (uint16_t offset = 0; offset < sizeof(frame); offset += 30) {
    uint8_t count = sizeof(frame) - offset > 30 ? 30 : (uint8_t)(sizeof(frame) - offset);
    Wire.beginTransmission(OLED_ADDR);
    Wire.write((uint8_t)0x40);
    for (uint8_t i = 0; i < count; i++) Wire.write(frame[offset + i]);
    Wire.endTransmission();
  }
}

// ─── Drawing ────────────────────────────────────────────────────────────────

static void clearFrame() { memset(frame, 0, sizeof(frame)); }

static void px(int16_t x, int16_t y) {
  if (x < 0 || x >= SCREEN_W || y < 0 || y >= SCREEN_H) return;
  frame[(y >> 3) * SCREEN_W + x] |= (uint8_t)1 << (y & 7);
}

static void fillRect(int16_t x, int16_t y, int8_t w, int8_t h) {
  for (int8_t row = 0; row < h; row++)
    for (int8_t col = 0; col < w; col++) px(x + col, y + row);
}

// Decimal text without pulling in avr-libc's printf machinery.
static void u16ToText(uint16_t value, char *out) {
  char digits[5];
  uint8_t count = 0;
  do { digits[count++] = (char)('0' + value % 10); value /= 10; } while (value && count < 5);
  uint8_t i = 0;
  while (count) out[i++] = digits[--count];
  out[i] = 0;
}

// 3x5 font, three columns per glyph, bit 0 is the top row.
static const uint8_t *glyph(char c) {
  static const uint8_t BLANK[3] = {0, 0, 0};
  static const uint8_t DIGITS[10][3] = {
    {0x1F, 0x11, 0x1F}, {0x12, 0x1F, 0x10}, {0x1D, 0x15, 0x17}, {0x15, 0x15, 0x1F},
    {0x07, 0x07, 0x1F}, {0x17, 0x15, 0x1D}, {0x1F, 0x15, 0x1D}, {0x01, 0x01, 0x1F},
    {0x1F, 0x15, 0x1F}, {0x1F, 0x15, 0x1D},
  };
  static const uint8_t LETTERS[14][3] = {
    {0x1E, 0x01, 0x1E},  // A
    {0x1F, 0x15, 0x15},  // E
    {0x0E, 0x11, 0x1D},  // G
    {0x1F, 0x02, 0x1F},  // M
    {0x1F, 0x11, 0x1F},  // O
    {0x1F, 0x05, 0x1A},  // R
    {0x11, 0x05, 0x0D},  // S
    {0x0F, 0x10, 0x0F},  // V
    {0x1F, 0x11, 0x11},  // D
    {0x1F, 0x05, 0x02},  // P
    {0x1F, 0x15, 0x0A},  // B
    {0x1F, 0x10, 0x1F},  // U
    {0x01, 0x1F, 0x01},  // T
    {0x1F, 0x10, 0x1F},  // N
  };
  static const char LETTER_SET[] = "AEGMORSVDPBUTN";
  if (c >= '0' && c <= '9') return DIGITS[c - '0'];
  const char *found = strchr(LETTER_SET, c);
  if (found && *found) return LETTERS[found - LETTER_SET];
  return BLANK;
}

static void textAt(int16_t x, int16_t y, const char *text) {
  for (; *text; text++, x += 4) {
    const uint8_t *columns = glyph(*text);
    for (uint8_t col = 0; col < 3; col++)
      for (uint8_t row = 0; row < 5; row++)
        if (columns[col] >> row & 1) px(x + col, y + row);
  }
}

static void textRight(int16_t right, int16_t y, const char *text) {
  textAt(right - (int16_t)(4 * strlen(text)) + 1, y, text);
}

// 16x16 dino, one 16-bit mask per row, bit 0 is the left column.
static const uint16_t DINO[DINO_H] = {
  0x07C0, 0x0FE0, 0x0BE0, 0x0BE0, 0x0BFF, 0x0BFF, 0x1FF0, 0x4FF0,
  0xCFF0, 0xDFF0, 0x4F80, 0x0F80, 0x1C40, 0x1840, 0x1860, 0x0000,
};

static void drawDino(int16_t x, int16_t y) {
  for (uint8_t row = 0; row < DINO_H; row++)
    for (uint8_t col = 0; col < DINO_W; col++)
      if (DINO[row] >> col & 1) px(x + col, y + row);
}

// A cactus is a stem with two arms; 6 columns wide, 14 tall.
static void drawCactus(int16_t x, int16_t y) {
  fillRect(x + 2, y, 2, 14);        // stem
  fillRect(x, y + 3, 2, 4);         // left arm
  fillRect(x + 2, y + 6, 2, 1);     // left elbow
  fillRect(x + 4, y + 5, 2, 4);     // right arm
}

static void drawGround() {
  // int16_t, not int8_t: an 8-bit counter can never reach SCREEN_W (128) and
  // wraps to -128 instead, which is an infinite loop on AVR and on a host.
  for (int16_t x = 0; x < SCREEN_W; x++) {
    px(x, GROUND_Y);
    if ((x >> 2) & 1) px(x, GROUND_Y + 1);
  }
}

// ─── Game state ─────────────────────────────────────────────────────────────

struct Obstacle {
  int16_t x;      // left edge in pixels, -1 when the slot is free
  uint8_t height;
};

static Obstacle obstacles[3];
static int16_t dinoBottom;      // bottom of the dino, in quarter pixels
static int16_t velocity;
static uint16_t score;
static uint16_t best;
static uint8_t speed;           // pixels per frame
static uint32_t spawnCooldown;
static bool wasPressed;

static void resetGame() {
  for (uint8_t i = 0; i < 3; i++) { obstacles[i].x = -1; obstacles[i].height = 14; }
  dinoBottom = GROUND_Y * SUBPIXEL;
  velocity = 0;
  score = 0;
  speed = 2;
  spawnCooldown = 600;
  wasPressed = digitalRead(BUTTON_PIN) == LOW;
}

static void updateScroll(uint16_t elapsedMs) {
  for (uint8_t i = 0; i < 3; i++) {
    if (obstacles[i].x < 0) continue;
    obstacles[i].x -= speed;
    if (obstacles[i].x < -8) obstacles[i].x = -1;
  }
  // One new cactus every 1.2 s at the start, tightening to 0.7 s at speed 5.
  if (elapsedMs >= spawnCooldown) {
    spawnCooldown = 1200 - (uint16_t)(speed - 2) * 120;
    for (uint8_t i = 0; i < 3; i++) {
      if (obstacles[i].x >= 0) continue;
      obstacles[i].x = SCREEN_W + 4;
      obstacles[i].height = 14;
      break;
    }
  } else {
    spawnCooldown -= elapsedMs;
  }
}

// Two boxes, slightly inside the artwork: the tail and the snout are 2 px of
// pixels that should not kill you, and the cactus arms do not count either.
static bool collides() {
  int16_t dinoTop = dinoBottom / SUBPIXEL - DINO_H;
  int16_t dinoLeft = DINO_X + 2, dinoRight = DINO_X + 14, dinoLow = dinoTop + DINO_H - 2;
  for (uint8_t i = 0; i < 3; i++) {
    if (obstacles[i].x < 0) continue;
    int16_t left = obstacles[i].x + 1, right = obstacles[i].x + 5;
    int16_t top = GROUND_Y - obstacles[i].height;
    if (dinoLeft < right && left < dinoRight && dinoTop < GROUND_Y - 1 && top < dinoLow) return true;
  }
  return false;
}

static void render(bool gameOver) {
  clearFrame();
  drawGround();
  char buffer[6];
  if (gameOver) {
    // One clean banner: the playfield would fight the text at this resolution.
    textAt(26, 12, "GAME");
    textAt(26, 20, "OVER");
    textAt(20, 32, "SCORE");
    u16ToText(best, buffer);
    textAt(44, 32, buffer);
    textAt(14, 46, "PRESS BUTTON");
  } else {
    for (uint8_t i = 0; i < 3; i++)
      if (obstacles[i].x >= -6) drawCactus(obstacles[i].x, GROUND_Y - obstacles[i].height);
    drawDino(DINO_X, dinoBottom / SUBPIXEL - DINO_H);
    u16ToText(score, buffer);
    textRight(SCREEN_W - 2, 2, buffer);
  }
  oledFlush();
}

// ─── Setup / loop ───────────────────────────────────────────────────────────

void setup() {
  Serial.begin(9600);
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  oledBegin();
  best = 0;
  resetGame();
  Serial.println(F("Dino: press the button to jump."));
  render(false);
}

void loop() {
  static uint32_t lastFrame = 0;
  static uint32_t lastSpawnClock = 0;
  static bool gameOver = false;
  static uint32_t gameOverAt = 0;

  uint32_t now = millis();
  if (now - lastFrame < FRAME_MS) return;

  // Elapsed time since the previous frame, used to keep the spawn rhythm in
  // real seconds even if the bus makes a frame slow.
  uint16_t elapsed = (uint16_t)(now - lastSpawnClock);
  lastSpawnClock = now;
  lastFrame = now;

  bool pressed = digitalRead(BUTTON_PIN) == LOW;
  bool newPress = pressed && !wasPressed;
  wasPressed = pressed;

  if (gameOver) {
    if (newPress && now - gameOverAt > 800) {
      gameOver = false;
      resetGame();
    }
    render(true);
    return;
  }

  // y grows downwards, so a jump gives a positive velocity that lowers
  // dinoBottom, and landing is the moment dinoBottom comes back to the ground.
  if (newPress && dinoBottom >= GROUND_Y * SUBPIXEL) velocity = JUMP_VELOCITY;

  velocity -= GRAVITY;
  dinoBottom -= velocity;
  if (dinoBottom >= GROUND_Y * SUBPIXEL) {
    dinoBottom = GROUND_Y * SUBPIXEL;
    velocity = 0;
  }

  updateScroll(elapsed);
  score++;
  if (speed < 5 && score % 220 == 0) speed++;

  if (collides()) {
    gameOver = true;
    gameOverAt = now;
    if (score > best) best = score;
    Serial.print(F("Crashed. Score "));
    Serial.println(score);
  }
  render(gameOver);
}
