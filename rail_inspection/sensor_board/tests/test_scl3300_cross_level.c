#include "scl3300.h"

#include <assert.h>
#include <math.h>
#include <stdio.h>

int main(void) {
    float cross_level_mm = 0.0f;

    assert(scl3300_cross_level_from_raw(1200, 1660.0f, &cross_level_mm) == 0);
    assert(fabsf(cross_level_mm - 166.0f) < 0.001f);

    assert(scl3300_cross_level_from_raw(1200, 1680.0f, &cross_level_mm) == 0);
    assert(fabsf(cross_level_mm - 168.0f) < 0.001f);

    assert(scl3300_cross_level_from_raw(-1200, 1680.0f, &cross_level_mm) == 0);
    assert(fabsf(cross_level_mm + 168.0f) < 0.001f);

    assert(scl3300_cross_level_from_raw(1200, 0.0f, &cross_level_mm) != 0);
    assert(scl3300_cross_level_from_raw(1200, NAN, &cross_level_mm) != 0);

    puts("SCL3300 cross-level tests passed");
    return 0;
}
