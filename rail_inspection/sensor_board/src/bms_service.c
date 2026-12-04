/*
 * bms_service.c -- low-overhead Daly BMS SOC reader for the BeagleBone.
 *
 * It reads Daly frames 0x90 through 0x98 at a low priority and publishes
 * /tmp/battery_status.json only when SOC changes.
 * Keeping UART handling out of the Python/UI process prevents serial waits,
 * retries, and filesystem churn from interfering with dashboard rendering.
 */

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

#define DALY_FRAME_SIZE 13
#define DALY_START 0xA5
#define DALY_HOST  0x40
#define DALY_BMS   0x01
#define DALY_SOC_COMMAND 0x90
#define STATUS_PATH "/tmp/battery_status.json"

static volatile sig_atomic_t g_running = 1;

static void on_signal(int signum) { (void)signum; g_running = 0; }

static uint8_t checksum(const uint8_t *data, size_t length) {
    unsigned sum = 0;
    for (size_t i = 0; i < length; ++i) sum += data[i];
    return (uint8_t)(sum & 0xffu);
}

static void sleep_ms(long ms) {
    struct timespec delay = { ms / 1000, (ms % 1000) * 1000000L };
    while (nanosleep(&delay, &delay) != 0 && errno == EINTR && g_running) {}
}

static int open_uart(const char *port) {
    int fd = open(port, O_RDWR | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return -1;

    struct termios tty;
    if (tcgetattr(fd, &tty) != 0) { close(fd); return -1; }
    cfmakeraw(&tty);
    cfsetispeed(&tty, B9600);
    cfsetospeed(&tty, B9600);
    tty.c_cflag = (tty.c_cflag & ~(PARENB | CSTOPB | CSIZE | CRTSCTS)) | CS8 | CLOCAL | CREAD;
    tty.c_cc[VMIN] = 0;
    tty.c_cc[VTIME] = 0;
    if (tcsetattr(fd, TCSANOW, &tty) != 0) { close(fd); return -1; }
    tcflush(fd, TCIOFLUSH);
    return fd;
}

static bool valid_frame(const uint8_t frame[DALY_FRAME_SIZE], uint8_t expected_command) {
    return frame[0] == DALY_START && frame[1] == DALY_BMS &&
           frame[2] == expected_command && frame[3] == 0x08 &&
           frame[12] == checksum(frame, 12);
}

static int request_frame(int fd, uint8_t command, uint8_t frame[DALY_FRAME_SIZE]) {
    uint8_t request[DALY_FRAME_SIZE] = { DALY_START, DALY_HOST, command, 0x08 };
    request[12] = checksum(request, 12);
    tcflush(fd, TCIFLUSH);
    if (write(fd, request, sizeof(request)) != (ssize_t)sizeof(request)) return -1;
    if (tcdrain(fd) != 0) return -1;

    uint8_t buffer[64];
    size_t used = 0;
    const int timeout_ms = 450;
    int elapsed = 0;
    while (elapsed < timeout_ms && g_running) {
        struct pollfd pfd = { .fd = fd, .events = POLLIN };
        int wait_ms = timeout_ms - elapsed;
        int rc = poll(&pfd, 1, wait_ms);
        if (rc <= 0) return -1;
        uint8_t temp[32];
        ssize_t got = read(fd, temp, sizeof(temp));
        if (got <= 0) continue;
        for (ssize_t i = 0; i < got; ++i) {
            if (used == sizeof(buffer)) { memmove(buffer, buffer + 1, --used); }
            buffer[used++] = temp[i];
            if (used >= DALY_FRAME_SIZE) {
                for (size_t start = 0; start + DALY_FRAME_SIZE <= used; ++start) {
                    if (valid_frame(buffer + start, command)) {
                        memcpy(frame, buffer + start, DALY_FRAME_SIZE);
                        return 0;
                    }
                }
            }
        }
        elapsed += 10; /* poll returns as data arrives; cap is still bounded by serial timeout. */
    }
    return -1;
}

/* Issue all standard Daly V1.2 diagnostic commands.  Frames 0x95 and 0x96
 * may have multiple replies; the next request flushes any remaining frames.
 * The UI needs only 0x90, while the rest remain available for diagnostics. */
static int poll_all_commands(int fd, uint8_t soc_frame[DALY_FRAME_SIZE]) {
    static const uint8_t commands[] = { 0x90, 0x91, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98 };
    int soc_ok = -1;
    for (size_t i = 0; i < sizeof(commands); ++i) {
        uint8_t reply[DALY_FRAME_SIZE];
        if (request_frame(fd, commands[i], reply) == 0) {
            if (commands[i] == DALY_SOC_COMMAND) {
                memcpy(soc_frame, reply, DALY_FRAME_SIZE);
                soc_ok = 0;
            }
        }
    }
    return soc_ok;
}

static int publish_status(const char *port, const uint8_t frame[DALY_FRAME_SIZE]) {
    const double voltage = ((frame[4] << 8) | frame[5]) / 10.0;
    const double current = (((frame[8] << 8) | frame[9]) - 30000) / 10.0;
    const double soc = ((frame[10] << 8) | frame[11]) / 10.0;
    char temporary[128];
    snprintf(temporary, sizeof(temporary), "%s.tmp.%ld", STATUS_PATH, (long)getpid());
    FILE *out = fopen(temporary, "w");
    if (!out) return -1;
    time_t now = time(NULL);
    fprintf(out,
        "{\n  \"connected\": true,\n  \"retain\": true,\n"
        "  \"port\": \"%s\",\n  \"source\": \"native_bms_0x90\",\n"
        "  \"soc_pct\": %.1f,\n  \"total_voltage_v\": %.1f,\n"
        "  \"current_a\": %.1f,\n  \"unix_ts\": %ld\n}\n",
        port, soc, voltage, current, (long)now);
    if (fclose(out) != 0 || rename(temporary, STATUS_PATH) != 0) {
        unlink(temporary);
        return -1;
    }
    return 0;
}

int main(int argc, char **argv) {
    const char *port = "/dev/ttyS5";
    unsigned interval_s = 60;
    for (int i = 1; i < argc; ++i) {
        if (!strcmp(argv[i], "--port") && i + 1 < argc) port = argv[++i];
        else if (!strcmp(argv[i], "--interval") && i + 1 < argc) interval_s = (unsigned)strtoul(argv[++i], NULL, 10);
        else { fprintf(stderr, "Usage: %s [--port /dev/ttyS2] [--interval 5]\n", argv[0]); return 2; }
    }
    if (interval_s < 5) interval_s = 5;
    setpriority(PRIO_PROCESS, 0, 10);
    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);
    fprintf(stderr, "[BMS-NATIVE] Full Daly 0x90-0x98 service: port=%s interval=%us\n", port, interval_s);

    int fd = -1;
    int last_soc_tenths = -1;
    while (g_running) {
        if (fd < 0) fd = open_uart(port);
        uint8_t frame[DALY_FRAME_SIZE];
        if (fd >= 0 && poll_all_commands(fd, frame) == 0) {
            int soc_tenths = (frame[10] << 8) | frame[11];
            if (soc_tenths != last_soc_tenths) {
                if (publish_status(port, frame) == 0) {
                    last_soc_tenths = soc_tenths;
                    fprintf(stderr, "[BMS-NATIVE] SOC %.1f%% published\n", soc_tenths / 10.0);
                }
            }
        } else if (fd >= 0) {
            close(fd);
            fd = -1;
        }
        for (unsigned slept = 0; g_running && slept < interval_s; ++slept) sleep_ms(1000);
    }
    if (fd >= 0) close(fd);
    return 0;
}
