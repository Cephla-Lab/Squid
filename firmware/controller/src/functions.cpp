#include "functions.h"
#include "utils/focus_wheel.h"
#include "utils/panel_lock.h"

#include "trigger_pins.h"

#include "trigger_pins.h"

void set_DAC8050x_gain(uint8_t div, uint8_t gains) 
{
  uint16_t value = 0;
  value = (div << 8) + gains; 
  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE2));
  digitalWrite(DAC8050x_CS_pin, LOW);
  SPI.transfer(DAC8050x_GAIN_ADDR);
  SPI.transfer16(value);
  digitalWrite(DAC8050x_CS_pin, HIGH);
  SPI.endTransaction();
}

// REFDIV-E = 0 (no div), BUFF7-GAIN = 0 (no gain) 1 for channel 0-6, 2 for channel 7
void set_DAC8050x_default_gain()
{
  set_DAC8050x_gain(0x00, 0x80);
}

void set_DAC8050x_config()
{
  uint16_t value = 0;
  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE2));
  digitalWrite(DAC8050x_CS_pin, LOW);
  SPI.transfer(DAC8050x_CONFIG_ADDR);
  SPI.transfer16(value);
  digitalWrite(DAC8050x_CS_pin, HIGH);
  SPI.endTransaction();
}

void set_DAC8050x_output(int channel, uint16_t value)
{
  if (channel >= 0 && channel < 8)
  {
    // Kept for the startup reply: a relaunched host learns where the objective piezo is without moving it
    dac_output_code[channel] = value;
    dac_output_written |= uint8_t(1 << channel);
  }
  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE2));
  digitalWrite(DAC8050x_CS_pin, LOW);
  SPI.transfer(DAC8050x_DAC_ADDR + channel);
  SPI.transfer16(value);
  digitalWrite(DAC8050x_CS_pin, HIGH);
  SPI.endTransaction();
}

/***************************************************************************************************/
/*******************************************  LED Array  *******************************************/
/***************************************************************************************************/
void set_all(CRGB * matrix, uint8_t r, uint8_t g, uint8_t b)
{
  for (int i = 0; i < NUM_LEDS; i++)
    matrix[i].setRGB(r, g, b);
}

void set_left(CRGB * matrix, uint8_t r, uint8_t g, uint8_t b)
{
  for (int i = 0; i < NUM_LEDS / 2; i++)
    matrix[i].setRGB(r, g, b);
}

void set_right(CRGB * matrix, uint8_t r, uint8_t g, uint8_t b)
{
  for (int i = NUM_LEDS / 2; i < NUM_LEDS; i++)
    matrix[i].setRGB(r, g, b);
}

void set_top(CRGB * matrix, uint8_t r, uint8_t g, uint8_t b)
{
  static const int LED_matrix_top[] = {
        0, 1, 2, 3,
        15, 14, 13, 12,
        16, 17, 18, 19, 20, 21,
        39, 38, 37, 36, 35, 34,
        40, 41, 42, 43, 44, 45,
        63, 62, 61, 60, 59, 58,
        64, 65, 66, 67, 68, 69,
        87, 86, 85, 84, 83, 82,
        88, 89, 90, 91, 92, 93,
        111, 110, 109, 108, 107, 106,
        112, 113, 114, 115,
        127, 126, 125, 124};
  for (int i = 0; i < 64; i++)
    matrix[LED_matrix_top[i]].setRGB(r,g,b);
}

void set_bottom(CRGB * matrix, uint8_t r, uint8_t g, uint8_t b)
{
  static const int LED_matrix_bottom[] = {
        4, 5, 6, 7,
        11, 10, 9, 8,
        22, 23, 24, 25, 26, 27,
        33, 32, 31, 30, 29, 28,
        46, 47, 48, 49, 50, 51,
        57, 56, 55, 54, 53, 52,
        70, 71, 72, 73, 74, 75,
        81, 80, 79, 78, 77, 76,
        94, 95, 96, 97, 98, 99,
        105, 104, 103, 102, 101, 100,
        116, 117, 118, 119,
        123, 122, 121, 120};
  for (int i = 0; i < 64; i++)
    matrix[LED_matrix_bottom[i]].setRGB(r,g,b);
}

void set_low_na(CRGB * matrix, uint8_t r, uint8_t g, uint8_t b)
{
  // matrix[44].setRGB(r,g,b);
  matrix[45].setRGB(r, g, b);
  matrix[46].setRGB(r, g, b);
  // matrix[47].setRGB(r,g,b);
  matrix[56].setRGB(r, g, b);
  matrix[57].setRGB(r, g, b);
  matrix[58].setRGB(r, g, b);
  matrix[59].setRGB(r, g, b);
  matrix[68].setRGB(r, g, b);
  matrix[69].setRGB(r, g, b);
  matrix[70].setRGB(r, g, b);
  matrix[71].setRGB(r, g, b);
  // matrix[80].setRGB(r,g,b);
  matrix[81].setRGB(r, g, b);
  matrix[82].setRGB(r, g, b);
  // matrix[83].setRGB(r,g,b);
}

void set_left_dot(CRGB * matrix, uint8_t r, uint8_t g, uint8_t b)
{
  matrix[3].setRGB(r, g, b);
  matrix[4].setRGB(r, g, b);
  matrix[11].setRGB(r, g, b);
  matrix[12].setRGB(r, g, b);
}

void set_right_dot(CRGB * matrix, uint8_t r, uint8_t g, uint8_t b)
{
  matrix[115].setRGB(r, g, b);
  matrix[116].setRGB(r, g, b);
  matrix[123].setRGB(r, g, b);
  matrix[124].setRGB(r, g, b);
}

void clear_matrix(CRGB * matrix)
{
  for (int i = 0; i < NUM_LEDS; i++)
    matrix[i].setRGB(0, 0, 0);
  FastLED.show();
}

void turn_on_LED_matrix_pattern(CRGB * matrix, int pattern, uint8_t led_matrix_r, uint8_t led_matrix_g, uint8_t led_matrix_b)
{

  led_matrix_r = (float(led_matrix_r) / 255) * LED_MATRIX_MAX_INTENSITY;
  led_matrix_g = (float(led_matrix_g) / 255) * LED_MATRIX_MAX_INTENSITY;
  led_matrix_b = (float(led_matrix_b) / 255) * LED_MATRIX_MAX_INTENSITY;

  // clear matrix
  set_all(matrix, 0, 0, 0);

  switch (pattern)
  {
    case ILLUMINATION_SOURCE_LED_ARRAY_FULL:
      set_all(matrix, led_matrix_g * GREEN_ADJUSTMENT_FACTOR, led_matrix_r * RED_ADJUSTMENT_FACTOR, led_matrix_b * BLUE_ADJUSTMENT_FACTOR);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LEFT_HALF:
      set_left(matrix, led_matrix_g * GREEN_ADJUSTMENT_FACTOR, led_matrix_r * RED_ADJUSTMENT_FACTOR, led_matrix_b * BLUE_ADJUSTMENT_FACTOR);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_RIGHT_HALF:
      set_right(matrix, led_matrix_g * GREEN_ADJUSTMENT_FACTOR, led_matrix_r * RED_ADJUSTMENT_FACTOR, led_matrix_b * BLUE_ADJUSTMENT_FACTOR);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LEFTB_RIGHTR:
      set_left(matrix, 0, 0, led_matrix_b * BLUE_ADJUSTMENT_FACTOR);
      set_right(matrix, 0, led_matrix_r * RED_ADJUSTMENT_FACTOR, 0);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LOW_NA:
      set_low_na(matrix, led_matrix_g * GREEN_ADJUSTMENT_FACTOR, led_matrix_r * RED_ADJUSTMENT_FACTOR, led_matrix_b * BLUE_ADJUSTMENT_FACTOR);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LEFT_DOT:
      set_left_dot(matrix, led_matrix_g * GREEN_ADJUSTMENT_FACTOR, led_matrix_r * RED_ADJUSTMENT_FACTOR, led_matrix_b * BLUE_ADJUSTMENT_FACTOR);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_RIGHT_DOT:
      set_right_dot(matrix, led_matrix_g * GREEN_ADJUSTMENT_FACTOR, led_matrix_r * RED_ADJUSTMENT_FACTOR, led_matrix_b * BLUE_ADJUSTMENT_FACTOR);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_TOP_HALF:
      set_top(matrix, led_matrix_g*GREEN_ADJUSTMENT_FACTOR, led_matrix_r*RED_ADJUSTMENT_FACTOR, led_matrix_b*BLUE_ADJUSTMENT_FACTOR);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_BOTTOM_HALF:
      set_bottom(matrix, led_matrix_g*GREEN_ADJUSTMENT_FACTOR, led_matrix_r*RED_ADJUSTMENT_FACTOR, led_matrix_b*BLUE_ADJUSTMENT_FACTOR);
      break;
  }
  FastLED.show();
}

/***************************************************************************************************/
/************************************ camera trigger and strobe ************************************/
/***************************************************************************************************/
bool trigger_asserted[6] = {false, false, false, false, false, false};
bool control_strobe[6] = {false, false, false, false, false, false};
bool strobe_output_level[6] = {LOW, LOW, LOW, LOW, LOW, LOW};
bool strobe_on[6] = {false, false, false, false, false, false};
unsigned long strobe_delay[6] = {0, 0, 0, 0, 0, 0};
uint32_t illumination_on_time[6] = {0, 0, 0, 0, 0, 0};
long timestamp_trigger_rising_edge[6] = {0, 0, 0, 0, 0, 0};
// Source latched at strobe start, used at strobe end to turn off the SAME
// port we turned on. Without this, a channel switch (set_illumination from
// Python) between strobe start and end would cause the strobe end to turn off
// the new channel and leave the old one stuck HIGH. Written and read only
// inside ISR_strobeTimer, so neither volatile nor noInterrupts() are required.
static int strobe_active_source[6] = {0, 0, 0, 0, 0, 0};
volatile uint8_t trigger_mode = 0;
IntervalTimer strobeTimer;

/***************************************************************************************************/
/***************************************** illumination ********************************************/
/***************************************************************************************************/

CRGB matrix[NUM_LEDS] = {0};

// Forward declaration: defined later in this file alongside turn_off_all_ports.
static void turn_off_all_ports_pins_only();

// Turn on the port/matrix corresponding to a specific source code, without
// touching the global illumination_is_on flag. The strobe ISR uses this with
// the latched source so the ON pin matches what the OFF helper will turn off
// (symmetric with turn_off_illumination_source()).
static void turn_on_illumination_source(int source)
{
  int port_index = illumination_source_to_port_index(source);
  if (port_index >= 0)
    illumination_port_is_on[port_index] = true;

  switch (source)
  {
    case ILLUMINATION_SOURCE_LED_ARRAY_FULL:
      turn_on_LED_matrix_pattern(matrix, ILLUMINATION_SOURCE_LED_ARRAY_FULL, led_matrix_r, led_matrix_g, led_matrix_b);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LEFT_HALF:
      turn_on_LED_matrix_pattern(matrix, ILLUMINATION_SOURCE_LED_ARRAY_LEFT_HALF, led_matrix_r, led_matrix_g, led_matrix_b);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_RIGHT_HALF:
      turn_on_LED_matrix_pattern(matrix, ILLUMINATION_SOURCE_LED_ARRAY_RIGHT_HALF, led_matrix_r, led_matrix_g, led_matrix_b);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LEFTB_RIGHTR:
      turn_on_LED_matrix_pattern(matrix, ILLUMINATION_SOURCE_LED_ARRAY_LEFTB_RIGHTR, led_matrix_r, led_matrix_g, led_matrix_b);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LOW_NA:
      turn_on_LED_matrix_pattern(matrix, ILLUMINATION_SOURCE_LED_ARRAY_LOW_NA, led_matrix_r, led_matrix_g, led_matrix_b);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LEFT_DOT:
      turn_on_LED_matrix_pattern(matrix, ILLUMINATION_SOURCE_LED_ARRAY_LEFT_DOT, led_matrix_r, led_matrix_g, led_matrix_b);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_RIGHT_DOT:
      turn_on_LED_matrix_pattern(matrix, ILLUMINATION_SOURCE_LED_ARRAY_RIGHT_DOT, led_matrix_r, led_matrix_g, led_matrix_b);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_TOP_HALF:
      turn_on_LED_matrix_pattern(matrix,ILLUMINATION_SOURCE_LED_ARRAY_TOP_HALF,led_matrix_r,led_matrix_g,led_matrix_b);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_BOTTOM_HALF:
      turn_on_LED_matrix_pattern(matrix,ILLUMINATION_SOURCE_LED_ARRAY_BOTTOM_HALF,led_matrix_r,led_matrix_g,led_matrix_b);
      break;
    case ILLUMINATION_SOURCE_LED_EXTERNAL_FET:
      break;
    case ILLUMINATION_D1:
      if(INTERLOCK_OK())
        digitalWrite(PIN_ILLUMINATION_D1, HIGH);
      break;
    case ILLUMINATION_D2:
      if(INTERLOCK_OK())
        digitalWrite(PIN_ILLUMINATION_D2, HIGH);
      break;
    case ILLUMINATION_D3:
      if(INTERLOCK_OK())
        digitalWrite(PIN_ILLUMINATION_D3, HIGH);
      break;
    case ILLUMINATION_D4:
      if(INTERLOCK_OK())
        digitalWrite(PIN_ILLUMINATION_D4, HIGH);
      break;
    case ILLUMINATION_D5:
      if(INTERLOCK_OK())
        digitalWrite(PIN_ILLUMINATION_D5, HIGH);
      break;
  }
}

void turn_on_illumination()
{
  illumination_is_on = true;
  turn_on_illumination_source(illumination_source);
}

// Turn off the port/matrix corresponding to a specific source code, without
// touching the global illumination_is_on flag. The strobe ISR uses this to
// turn off the SAME source it turned on at strobe start, even if Python has
// since updated `illumination_source` while changing channels.
static void turn_off_illumination_source(int source)
{
  int port_index = illumination_source_to_port_index(source);
  if (port_index >= 0)
    illumination_port_is_on[port_index] = false;

  switch(source)
  {
    case ILLUMINATION_SOURCE_LED_ARRAY_FULL:
      clear_matrix(matrix);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LEFT_HALF:
      clear_matrix(matrix);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_RIGHT_HALF:
      clear_matrix(matrix);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LEFTB_RIGHTR:
      clear_matrix(matrix);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LOW_NA:
      clear_matrix(matrix);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_LEFT_DOT:
      clear_matrix(matrix);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_RIGHT_DOT:
      clear_matrix(matrix);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_TOP_HALF:
      clear_matrix(matrix);
      break;
    case ILLUMINATION_SOURCE_LED_ARRAY_BOTTOM_HALF:
      clear_matrix(matrix);
      break;
    case ILLUMINATION_SOURCE_LED_EXTERNAL_FET:
      break;
    case ILLUMINATION_D1:
      digitalWrite(PIN_ILLUMINATION_D1, LOW);
      break;
    case ILLUMINATION_D2:
      digitalWrite(PIN_ILLUMINATION_D2, LOW);
      break;
    case ILLUMINATION_D3:
      digitalWrite(PIN_ILLUMINATION_D3, LOW);
      break;
    case ILLUMINATION_D4:
      digitalWrite(PIN_ILLUMINATION_D4, LOW);
      break;
    case ILLUMINATION_D5:
      digitalWrite(PIN_ILLUMINATION_D5, LOW);
      break;
    default:
      // Unknown source code: fall back to a global shutdown so a forgotten
      // case (e.g. a future D6 in the ON switch but not here) can't leave
      // a pin stuck HIGH — the original bug class this fix is preventing.
      // Use the pins-only variant so this helper honors its "doesn't touch
      // illumination_is_on" contract; the ISR call sites own the guarded
      // clear of that flag.
      turn_off_all_ports_pins_only();
      break;
  }
}

void turn_off_illumination()
{
  turn_off_illumination_source(illumination_source);
  illumination_is_on = false;
}

void set_illumination(int source, uint16_t intensity)
{
  illumination_source = source;
  illumination_intensity = intensity * illumination_intensity_factor;

  // Update per-port intensity for D1-D5 sources (backward compatibility with new multi-port tracking)
  int port_index = illumination_source_to_port_index(source);
  if (port_index >= 0)
    illumination_port_intensity[port_index] = intensity;

  switch (source)
  {
    case ILLUMINATION_D1:
      set_DAC8050x_output(0, illumination_intensity);
      break;
    case ILLUMINATION_D2:
      set_DAC8050x_output(1, illumination_intensity);
      break;
    case ILLUMINATION_D3:
      set_DAC8050x_output(2, illumination_intensity);
      break;
    case ILLUMINATION_D4:
      set_DAC8050x_output(3, illumination_intensity);
      break;
    case ILLUMINATION_D5:
      set_DAC8050x_output(4, illumination_intensity);
      break;
  }
  if (illumination_is_on)
    turn_on_illumination(); //update the illumination
}

void set_illumination_led_matrix(int source, uint8_t r, uint8_t g, uint8_t b)
{
  illumination_source = source;
  led_matrix_r = r;
  led_matrix_g = g;
  led_matrix_b = b;
  if (illumination_is_on)
    turn_on_illumination(); //update the illumination
}

/***************************************************************************************************/
/********************************** Multi-port illumination control ********************************/
/***************************************************************************************************/

// illumination_source_to_port_index() is provided by utils/illumination_mapping.h
// to ensure firmware and tests use the same mapping logic.

// Gets GPIO pin for port index (0-15), returns -1 for unsupported ports
int port_index_to_pin(int port_index)
{
  switch (port_index)
  {
    case 0: return PIN_ILLUMINATION_D1;
    case 1: return PIN_ILLUMINATION_D2;
    case 2: return PIN_ILLUMINATION_D3;
    case 3: return PIN_ILLUMINATION_D4;
    case 4: return PIN_ILLUMINATION_D5;
    // Ports 5-15 can be added here as hardware expands
    default: return -1;
  }
}

// Gets DAC channel for port index (0-15), returns -1 for unsupported ports
static int port_index_to_dac_channel(int port_index)
{
  // Currently ports 0-4 map directly to DAC channels 0-4
  if (port_index >= 0 && port_index < 5)
    return port_index;
  return -1;
}

void turn_on_port(int port_index)
{
  if (port_index < 0 || port_index >= NUM_ILLUMINATION_PORTS)
    return;

  int pin = port_index_to_pin(port_index);
  if (pin < 0)
    return;

  if (INTERLOCK_OK())
  {
    digitalWrite(pin, HIGH);
    illumination_port_is_on[port_index] = true;
  }
}

void turn_off_port(int port_index)
{
  if (port_index < 0 || port_index >= NUM_ILLUMINATION_PORTS)
    return;

  int pin = port_index_to_pin(port_index);
  if (pin < 0)
    return;

  digitalWrite(pin, LOW);
  illumination_port_is_on[port_index] = false;
}

// Set DAC intensity for a specific port without changing on/off state.
// The intensity is scaled by illumination_intensity_factor before being sent to DAC.
// The unscaled value is stored in illumination_port_intensity[] for reference.
void set_port_intensity(int port_index, uint16_t intensity)
{
  if (port_index < 0 || port_index >= NUM_ILLUMINATION_PORTS)
    return;

  int dac_channel = port_index_to_dac_channel(port_index);
  if (dac_channel < 0)
    return;

  uint16_t scaled_intensity = intensity * illumination_intensity_factor;
  set_DAC8050x_output(dac_channel, scaled_intensity);
  illumination_port_intensity[port_index] = intensity;  // Store unscaled for reference
}

// Drive every illumination port LOW and clear the LED matrix without touching
// the global illumination_is_on flag. Used by turn_off_illumination_source()'s
// default-case fallback, where the ISR call sites own the guarded clear of
// illumination_is_on and must not see a transient false from this helper.
static void turn_off_all_ports_pins_only()
{
  for (int i = 0; i < NUM_ILLUMINATION_PORTS; i++)
  {
    int pin = port_index_to_pin(i);
    if (pin >= 0)
    {
      digitalWrite(pin, LOW);
      illumination_port_is_on[i] = false;
    }
  }
  clear_matrix(matrix);
}

// Safety shutdown: turns off ALL illumination (discrete ports + LED matrix).
// Called by the serial watchdog and TURN_OFF_ALL_PORTS command.
// Intentionally broad: when this fires, everything should go dark.
void turn_off_all_ports()
{
  turn_off_all_ports_pins_only();
  illumination_is_on = false;
}

// The hardware sequencer takes the camera triggers and the illumination ports over for a run
// (seq_start): whatever the per-command paths left behind is cleared first, so a run starts from
// dark, released outputs. Without this a port switched on before the run would stay lit through a
// burst of another channel, a strobe still pending in ISR_strobeTimer would light its source into
// the run, and do_camera_trigger() would release the shared trigger pin under the sequencer's
// first exposure. The strobe ISR reads these flags, hence the interrupt guard.
void cancel_legacy_camera_outputs()
{
  noInterrupts();
  for (int camera_channel = 0; camera_channel < NUM_CAMERA_TRIGGERS; camera_channel++)
  {
    control_strobe[camera_channel] = false;
    strobe_output_level[camera_channel] = LOW;
    trigger_asserted[camera_channel] = false;
    trigger_release(camera_channel);
  }
  turn_off_all_ports();
  interrupts();
}

void ISR_strobeTimer()
{
  for (int camera_channel = 0; camera_channel < NUM_CAMERA_TRIGGERS; camera_channel++)
  {
    // strobe pulse
    if (control_strobe[camera_channel])
    {
      if (illumination_on_time[camera_channel] <= 30000)
      {
        // if the illumination on time is smaller than 30 ms, use delayMicroseconds to control the pulse length to avoid pulse length jitter
        if ( ((micros() - timestamp_trigger_rising_edge[camera_channel]) >= strobe_delay[camera_channel]) && strobe_output_level[camera_channel] == LOW )
        {
          // Latch the source we turn on, so we turn off the same one below
          // even if illumination_source changes during the pulse. Both ON and
          // OFF helpers below take the latched source explicitly, so the pin
          // toggled HIGH here is exactly the one toggled LOW after the delay.
          strobe_active_source[camera_channel] = illumination_source;
          illumination_is_on = true;
          turn_on_illumination_source(strobe_active_source[camera_channel]);
          strobe_output_level[camera_channel] = HIGH;
          delayMicroseconds(illumination_on_time[camera_channel]);
          turn_off_illumination_source(strobe_active_source[camera_channel]);
          if (illumination_source == strobe_active_source[camera_channel])
            illumination_is_on = false;
          strobe_output_level[camera_channel] = LOW;
          control_strobe[camera_channel] = false;
        }
      }
      else
      {
        // start the strobe
        if ( ((micros() - timestamp_trigger_rising_edge[camera_channel]) >= strobe_delay[camera_channel]) && strobe_output_level[camera_channel] == LOW )
        {
          // Latch source before turning on, so the strobe-end branch below
          // turns off the SAME port even if Python changes illumination_source
          // between start and end (the race that left e.g. 640 nm stuck HIGH
          // after switching to 405 nm during live HW-triggered acquisition).
          // Both helpers take the latched source explicitly to make the ON/OFF
          // pair symmetric.
          strobe_active_source[camera_channel] = illumination_source;
          illumination_is_on = true;
          turn_on_illumination_source(strobe_active_source[camera_channel]);
          strobe_output_level[camera_channel] = HIGH;
        }
        // end the strobe
        if (((micros() - timestamp_trigger_rising_edge[camera_channel]) >= strobe_delay[camera_channel] + illumination_on_time[camera_channel]) && strobe_output_level[camera_channel] == HIGH)
        {
          turn_off_illumination_source(strobe_active_source[camera_channel]);
          // Only clear illumination_is_on if the active source is still the
          // one we strobed. If Python has switched channels and explicitly
          // turned on the new source, leave illumination_is_on as Python set it.
          if (illumination_source == strobe_active_source[camera_channel])
            illumination_is_on = false;
          strobe_output_level[camera_channel] = LOW;
          control_strobe[camera_channel] = false;
        }
      }
    }
  }
}

/***************************************************************************************************/
/******************************************* joystick **********************************************/
/***************************************************************************************************/
PacketSerial joystick_packetSerial;

// Reconnect safety (wheel baseline, timeout, joystick arming, packet checks) is in utils/joystick_panel.h.
// The panel is the operator's tool for BETWEEN commands (operator's rule, 2026-09-20: "the joystick panel
// should be disabled during commanded moves"). While the host has a move or a homing in progress on any
// axis, what the panel sends is DROPPED, not queued: a wheel count that rewrote the ramp target of a
// commanded Z move left the counter beside the target and the command IN_PROGRESS for ever (bench
// 2026-09-20), a count released after the acknowledgement would move the stage during the exposure, and
// a joystick deflection would drive X or Y under a stack. The wheel position is still tracked, so
// nothing is released when the lock-out ends.
// The host has a move, a homing or a homing preparation in progress on some axis: that command owns its
// axis until check_position() or the homing says it is done.
bool host_motion_in_progress()
{
  return X_commanded_movement_in_progress || Y_commanded_movement_in_progress || Z_commanded_movement_in_progress
      || W_commanded_movement_in_progress || W2_commanded_movement_in_progress
      || is_homing_X || is_homing_Y || is_homing_Z || is_homing_XY || is_homing_W || is_homing_W2
      || is_preparing_for_homing_X || is_preparing_for_homing_Y || is_preparing_for_homing_Z
      || is_preparing_for_homing_W || is_preparing_for_homing_W2;
}

bool panel_locked_out()
{
  // A hardware sequence (SEQ_RUN) locks the panel out for its length: the wheel's travel is dropped (the
  // sequencer owns the stack axis, and do_focus_control() stays off until the run ends) and a jog that
  // was under way when the run started is brought to rest by check_joystick(), which keeps running.
  return host_motion_in_progress() || seq_running();
}

void onJoystickPacketReceived(const uint8_t* buffer, size_t size)
{
  JoystickPanelInput in;
  if (!jp_on_packet(&joystick_panel, buffer, size, millis(), &in))
  {
    if (DEBUG_MODE)
      Serial.println("! joystick packet dropped !");
    return;
  }

  // Locked out (a commanded move or homing in progress, panel_locked_out()): the wheel's travel and the
  // joystick are dropped. The link has already taken this packet's wheel position as its baseline, so
  // nothing is released when the lock-out ends. An axis the joystick was already driving is brought to
  // rest by check_joystick() when the lock-out begins.
  if (panel_locked_out())
  {
    in.focus_delta = 0;
    in.delta_x = 0;
    in.delta_y = 0;
  }

  // Locked by the host (SET_PANEL_LOCK): the joystick reads centred and the wheel moves nothing
  pl_apply(panel_locked_by_host, &in);

  // The wheel delta the link accepted (reconnects re-based, noise dropped, and neither lock dropping it) goes
  // to Z, or with FOCUS_WHEEL_TO_HOST to the count the status packet reports (SET_FOCUS_WHEEL_MODE)
  fw_route_delta(focus_wheel_mode, in.focus_delta, &focusPosition, &focus_wheel_host_count);
  joystick_delta_x = JOYSTICK_SIGN_X * in.delta_x;
  joystick_delta_y = JOYSTICK_SIGN_Y * in.delta_y;
  btns = in.buttons;

  // temporary
  /*
    if(btns & 0x01)
    {
    joystick_button_pressed = true;
    joystick_button_pressed_timestamp = millis();
    // to add: ACK for the joystick panel
    }
  */

  flag_read_joystick = true;

}

/***************************************************************************************************/
/*********************************************  utils  *********************************************/
/***************************************************************************************************/
long signed2NBytesUnsigned(long signedLong, int N)
{
  long NBytesUnsigned = signedLong + pow(256L, N) / 2;
  //long NBytesUnsigned = signedLong + 8388608L;
  return NBytesUnsigned;
}

int sgn(int val) {
  if (val < 0) return -1;
  if (val == 0) return 0;
  return 1;
}
