// ESP32 energy can: the PC asks before releasing a skill; this board decides.
// The arena owns qi. The PC mirrors the arena's controller:energy snapshots
// (about 20Hz while playing) here, so this board never recharges on its own.
// Protocol (115200 baud, ASCII lines, qi in hundredths; see docs/esp32_energy.md):
//   PING                                   -> PONG <qi> <max>
//   COST <LABEL> <cost>                    (no reply)
//   SYNC <qi> <max> <imbalance> <infinite> (no reply)
//   REQ <id> <LABEL>                       -> OK <id> <qi>  |  NO <id> <qi> <reason>
// Reasons: STALE (no SYNC within STALE_MS), UNKNOWN (no COST yet),
// IMBALANCE, QI.

#include <Arduino.h>

const unsigned long STALE_MS = 500;  // treat older qi as "not castable"
const int LED_PIN = 2;               // on-board LED on most DevKit boards

struct Cost {
    char label[16];
    int cost;
};

const int MAX_COSTS = 8;
Cost costs[MAX_COSTS];
int costCount = 0;

int qi = 0;       // hundredths of one arena qi
int maxQi = 600;
bool imbalance = false;
bool infinite = false;
bool synced = false;
unsigned long lastSync = 0;
unsigned long ledUntil = 0;
char line[64];
size_t lineLength = 0;

int costOf(const char *label) {
    for (int i = 0; i < costCount; i++) {
        if (strcmp(costs[i].label, label) == 0) {
            return costs[i].cost;
        }
    }
    return -1;
}

void setCost(const char *label, int cost) {
    for (int i = 0; i < costCount; i++) {
        if (strcmp(costs[i].label, label) == 0) {
            costs[i].cost = cost;
            return;
        }
    }
    if (costCount < MAX_COSTS) {
        strncpy(costs[costCount].label, label, sizeof(costs[costCount].label) - 1);
        costs[costCount].label[sizeof(costs[costCount].label) - 1] = '\0';
        costs[costCount].cost = cost;
        costCount++;
    }
}

void deny(long id, const char *reason) {
    Serial.printf("NO %ld %d %s\n", id, qi, reason);
}

void handleRequest(long id, const char *label) {
    if (!synced || millis() - lastSync > STALE_MS) {
        deny(id, "STALE");
        return;
    }
    int cost = costOf(label);
    if (cost < 0) {
        deny(id, "UNKNOWN");
        return;
    }
    if (cost > 0 && !infinite) {
        if (imbalance) {
            deny(id, "IMBALANCE");
            return;
        }
        if (qi < cost) {
            deny(id, "QI");
            return;
        }
        // Hold the spend until the next SYNC brings the arena's real value.
        qi -= cost;
    }
    ledUntil = millis() + 150;
    Serial.printf("OK %ld %d\n", id, qi);
}

void handleLine(char *text) {
    char *command = strtok(text, " ");
    if (command == nullptr) {
        return;
    }
    if (strcmp(command, "PING") == 0) {
        Serial.printf("PONG %d %d\n", qi, maxQi);
    } else if (strcmp(command, "SYNC") == 0) {
        char *a = strtok(nullptr, " ");
        char *b = strtok(nullptr, " ");
        char *c = strtok(nullptr, " ");
        char *d = strtok(nullptr, " ");
        if (a != nullptr && b != nullptr && c != nullptr && d != nullptr) {
            qi = atoi(a);
            maxQi = atoi(b);
            imbalance = atoi(c) != 0;
            infinite = atoi(d) != 0;
            synced = true;
            lastSync = millis();
        }
    } else if (strcmp(command, "COST") == 0) {
        char *label = strtok(nullptr, " ");
        char *cost = strtok(nullptr, " ");
        if (label != nullptr && cost != nullptr) {
            setCost(label, atoi(cost));
        }
    } else if (strcmp(command, "REQ") == 0) {
        char *id = strtok(nullptr, " ");
        char *label = strtok(nullptr, " ");
        if (id != nullptr && label != nullptr) {
            handleRequest(atol(id), label);
        }
    }
}

void readSerial() {
    while (Serial.available() > 0) {
        char c = Serial.read();
        if (c == '\r') {
            continue;
        }
        if (c == '\n') {
            line[lineLength] = '\0';
            handleLine(line);
            lineLength = 0;
        } else if (lineLength < sizeof(line) - 1) {
            line[lineLength++] = c;
        } else {
            lineLength = 0;  // overlong line: drop it
        }
    }
}

void setup() {
    Serial.begin(115200);
    pinMode(LED_PIN, OUTPUT);
    Serial.printf("READY %d %d\n", qi, maxQi);
}

void loop() {
    unsigned long now = millis();
    readSerial();
    bool fresh = synced && now - lastSync <= STALE_MS;
    // Flash on grant; otherwise steady on while the arena reports full qi.
    digitalWrite(LED_PIN, (long)(ledUntil - now) > 0 || (fresh && qi >= maxQi) ? HIGH : LOW);
    delay(1);
}
