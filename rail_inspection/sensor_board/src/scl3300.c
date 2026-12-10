/*
 * scl3300.c -- Murata SCL3300-D01 SPI Driver
 */
#include "scl3300.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <unistd.h>
#include <fcntl.h>
#include <math.h>
#include <time.h>
#include <ctype.h>
#include <sys/ioctl.h>
#include <linux/spi/spidev.h>

static void ms_sleep(uint32_t ms) {
    struct timespec ts = { (time_t)(ms/1000u), (long)((ms%1000u)*1000000L) };
    nanosleep(&ts, NULL);
}
static void us_sleep(uint32_t us) {
    struct timespec ts = { 0, (long)(us * 1000L) };
    nanosleep(&ts, NULL);
}

uint8_t scl3300_crc8(uint8_t b0, uint8_t b1, uint8_t b2) {
    static uint8_t tbl[256];
    static int     rdy = 0;
    if (!rdy) {
        for (int i = 0; i < 256; i++) {
            uint8_t c = (uint8_t)i;
            for (int j = 0; j < 8; j++)
                c = (c & 0x80u) ? (uint8_t)((c << 1) ^ 0x1Du) : (uint8_t)(c << 1);
            tbl[i] = c;
        }
        rdy = 1;
    }
    uint8_t crc = 0xFFu;
    crc = tbl[crc ^ b0];
    crc = tbl[crc ^ b1];
    crc = tbl[crc ^ b2];
    return crc ^ 0xFFu;
}

static int spi_xfer32(int fd, uint32_t tx, uint32_t *rx_out) {
    uint8_t tx_buf[4], rx_buf[4];
    tx_buf[0] = (uint8_t)((tx >> 24) & 0xFFu);
    tx_buf[1] = (uint8_t)((tx >> 16) & 0xFFu);
    tx_buf[2] = (uint8_t)((tx >>  8) & 0xFFu);
    tx_buf[3] = (uint8_t)( tx        & 0xFFu);

    struct spi_ioc_transfer xfer;
    memset(&xfer, 0, sizeof(xfer));
    xfer.tx_buf        = (unsigned long)tx_buf;
    xfer.rx_buf        = (unsigned long)rx_buf;
    xfer.len           = 4;
    xfer.speed_hz      = SCL3300_SPI_SPEED_HZ;
    xfer.bits_per_word = 8;
    xfer.cs_change     = 0;
    xfer.delay_usecs   = SCL3300_CS_HIGH_US;

    if (ioctl(fd, SPI_IOC_MESSAGE(1), &xfer) < 0) {
        perror("[SCL3300] SPI_IOC_MESSAGE failed");
        return -1;
    }
    us_sleep(SCL3300_CS_HIGH_US);

    if (rx_out) {
        *rx_out = ((uint32_t)rx_buf[0] << 24) | ((uint32_t)rx_buf[1] << 16)
                | ((uint32_t)rx_buf[2] <<  8) | ((uint32_t)rx_buf[3]);
    }
    return 0;
}

static inline uint8_t frame_rs(uint32_t rx)   { return (uint8_t)((rx >> 24) & 0x03u); }
static inline int16_t frame_data(uint32_t rx)  { return (int16_t)((rx >>  8) & 0xFFFFu); }

static uint32_t axis_command_from_env(char *axis_out) {
    const char *axis = getenv("RAIL_SCL_AXIS");
    char selected = 'X';
    if (axis && *axis) {
        selected = (char)toupper((unsigned char)axis[0]);
    }
    switch (selected) {
    case 'Y':
        if (axis_out) *axis_out = 'Y';
        return CMD_READ_ACC_Y;
    case 'Z':
        if (axis_out) *axis_out = 'Z';
        return CMD_READ_ACC_Z;
    case 'X':
    default:
        if (axis_out) *axis_out = 'X';
        return CMD_READ_ACC_X;
    }
}
static inline int     frame_crc_ok(uint32_t rx) {
    uint8_t b0=(uint8_t)((rx>>24)&0xFF), b1=(uint8_t)((rx>>16)&0xFF),
            b2=(uint8_t)((rx>>8)&0xFF),  b3=(uint8_t)(rx&0xFF);
    return b3 == scl3300_crc8(b0, b1, b2);
}

static int read_whoami(int fd, uint8_t *whoami_out) {
    uint32_t rx;
    if (spi_xfer32(fd, CMD_READ_WHOAMI, &rx) < 0) return -1;
    if (spi_xfer32(fd, CMD_DUMMY, &rx) < 0) return -1;
    if (!frame_crc_ok(rx) || frame_rs(rx) != RS_NORMAL) return -1;
    *whoami_out = (uint8_t)(frame_data(rx) & 0xFF);
    return 0;
}

int scl3300_open(SCL3300 *dev) {
    memset(dev, 0, sizeof(SCL3300));
    dev->spi_fd = -1;
    dev->cross_axis_cmd = axis_command_from_env(&dev->cross_axis);

    const char *spi_dev = getenv("RAIL_SPI_DEV");
    if (!spi_dev || !*spi_dev) {
        const char *bus = getenv("RAIL_SPI_BUS");
        if (bus && bus[0] == '0') {
            spi_dev = "/dev/spidev0.0";
        } else {
            spi_dev = SCL3300_SPI_DEV_DEFAULT;
        }
    }

    dev->spi_fd = open(spi_dev, O_RDWR);
    if (dev->spi_fd < 0) {
        fprintf(stderr,
            "[SCL3300] Cannot open %s: %s\n"
            "          Check SPI pinmux and run as root\n",
            spi_dev, strerror(errno));
        return -1;
    }

    uint8_t  mode  = SCL3300_SPI_MODE;
    uint8_t  bits  = SCL3300_SPI_BITS;
    uint32_t speed = SCL3300_SPI_SPEED_HZ;
    if (ioctl(dev->spi_fd, SPI_IOC_WR_MODE,          &mode)  < 0 ||
        ioctl(dev->spi_fd, SPI_IOC_WR_BITS_PER_WORD, &bits)  < 0 ||
        ioctl(dev->spi_fd, SPI_IOC_WR_MAX_SPEED_HZ,  &speed) < 0) {
        fprintf(stderr, "[SCL3300] SPI config failed: %s\n", strerror(errno));
        goto fail;
    }
    printf("[SCL3300] %s @ %u Hz mode %u\n", spi_dev, speed, mode);

    uint32_t rx;
    /* Startup sequence per datasheet section 4.2 */
    ms_sleep(SCL3300_STARTUP_MS);
    printf("[SCL3300] SW_RESET...\n");
    if (spi_xfer32(dev->spi_fd, CMD_SW_RESET,      &rx) < 0) goto fail;
    ms_sleep(SCL3300_RESET_DELAY_MS);
    printf("[SCL3300] CHANGE_%s...\n", SCL3300_MODE_NAME);
    if (spi_xfer32(dev->spi_fd, SCL3300_MODE_CMD,  &rx) < 0) goto fail;
    ms_sleep(SCL3300_MODE_DELAY_MS);

    /* Three-transfer pipeline flush to get actual STATUS */
    printf("[SCL3300] Pipeline flush...\n");
    if (spi_xfer32(dev->spi_fd, CMD_READ_STATUS, &rx) < 0) goto fail;
    if (spi_xfer32(dev->spi_fd, CMD_READ_STATUS, &rx) < 0) goto fail;
    if (spi_xfer32(dev->spi_fd, CMD_DUMMY,        &rx) < 0) goto fail;

    dev->rs_field = frame_rs(rx);
    printf("[SCL3300] RS = 0x%02X (0x01=NORMAL)\n", dev->rs_field);

    if (dev->rs_field == RS_STARTUP) {
        ms_sleep(10);
        if (spi_xfer32(dev->spi_fd, CMD_READ_STATUS, &rx) < 0) goto fail;
        if (spi_xfer32(dev->spi_fd, CMD_DUMMY,        &rx) < 0) goto fail;
        dev->rs_field = frame_rs(rx);
        printf("[SCL3300] RS after extra wait = 0x%02X\n", dev->rs_field);
    }

    if (dev->rs_field == RS_HARD_ERR) {
        fprintf(stderr,
            "[SCL3300] HARD ERROR. Check AVDD=3.3V, AVSS/DVSS=GND, wiring.\n");
        goto fail;
    }

    {
        uint8_t whoami = 0;
        if (read_whoami(dev->spi_fd, &whoami) == 0) {
            printf("[SCL3300] WHOAMI = 0x%02X\n", whoami);
        } else {
            fprintf(stderr, "[SCL3300] WHOAMI read failed. SPI link may be marginal.\n");
        }
    }

    printf("[SCL3300] Cross-level axis: ACC_%c\n", dev->cross_axis);

    /* Prime pipeline for the configured acceleration axis. */
    if (spi_xfer32(dev->spi_fd, dev->cross_axis_cmd, &rx) < 0) goto fail;

    dev->initialized = 1;
    dev->healthy     = (dev->rs_field == RS_NORMAL);
    printf("[SCL3300] Ready. Healthy=%s\n", dev->healthy ? "YES" : "WARN");
    return 0;

fail:
    if (dev->spi_fd >= 0) { close(dev->spi_fd); dev->spi_fd = -1; }
    return -1;
}

int scl3300_cross_level_from_raw(int16_t raw, float measured_track_gauge_mm, float *out_mm) {
    if (!out_mm || !isfinite(measured_track_gauge_mm) || measured_track_gauge_mm <= 0.0f) {
        return -1;
    }

    float acc_g = (float)raw / SCL3300_SENSITIVITY;
    if (acc_g >  1.0f) acc_g =  1.0f;
    if (acc_g < -1.0f) acc_g = -1.0f;
    *out_mm = acc_g * measured_track_gauge_mm;
    return 0;
}

int scl3300_read_cross_level(SCL3300 *dev, float measured_track_gauge_mm, float *out_mm) {
    if (!dev || !out_mm || !isfinite(measured_track_gauge_mm) || measured_track_gauge_mm <= 0.0f) {
        return -1;
    }
    if (!dev->initialized || dev->spi_fd < 0) return -1;
    uint32_t rx;
    if (spi_xfer32(dev->spi_fd, dev->cross_axis_cmd, &rx) < 0) {
        dev->healthy = 0; return -1;
    }
    static int debug_count = 0;
    if (debug_count < 20 && getenv("SCL3300_DEBUG")) {
        fprintf(stderr, "[SCL3300DBG] rx=0x%08X rs=0x%02X data=%d crc=%d\n",
                rx, frame_rs(rx), (int)frame_data(rx), frame_crc_ok(rx));
        debug_count++;
    }
    if (!frame_crc_ok(rx)) {
        if (++dev->crc_error_count >= SCL3300_MAX_CRC_ERRORS) {
            dev->healthy = 0;
            fprintf(stderr, "[SCL3300] %u consecutive CRC errors\n",
                    dev->crc_error_count);
        }
        *out_mm = dev->last_cl_mm;
        return -1;
    }
    dev->crc_error_count = 0;
    dev->rs_field = frame_rs(rx);
    if (dev->rs_field != RS_NORMAL) {
        dev->healthy = 0; *out_mm = dev->last_cl_mm; return -1;
    }
    dev->healthy = 1;
    int16_t raw = frame_data(rx);
    float cl;
    if (scl3300_cross_level_from_raw(raw, measured_track_gauge_mm, &cl) != 0) {
        return -1;
    }
    dev->last_cl_mm = cl;
    *out_mm = cl;
    return 0;
}

bool scl3300_health_check(SCL3300 *dev) {
    if (!dev->initialized || dev->spi_fd < 0) return false;
    uint32_t rx;
    if (spi_xfer32(dev->spi_fd, CMD_READ_STATUS, &rx) < 0) return false;
    if (spi_xfer32(dev->spi_fd, CMD_READ_STATUS, &rx) < 0) return false;
    if (spi_xfer32(dev->spi_fd, CMD_DUMMY,        &rx) < 0) return false;
    dev->rs_field = frame_rs(rx);
    dev->healthy  = (dev->rs_field == RS_NORMAL);
    spi_xfer32(dev->spi_fd, CMD_READ_ACC_X, &rx);  /* re-prime pipeline */
    return dev->healthy;
}

void scl3300_close(SCL3300 *dev) {
    if (dev->spi_fd >= 0) { close(dev->spi_fd); dev->spi_fd = -1; }
    dev->initialized = 0;
    dev->healthy     = 0;
}
