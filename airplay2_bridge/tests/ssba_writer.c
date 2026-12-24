/* Compile only the upstream blockaudio backend. There is no AirPlay service
 * or audio device. The test passes a private, already-open FIFO by name. */
#include <assert.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>

#define CONFIG_AIRPLAY_2 1
#define _MDNS_H
typedef struct mdns_backend mdns_backend;
#define debug(...) ((void)0)
#define warn(...) abort()
#define die(...) abort()

#include "audio_blockaudio.c"
#include "sample_size.inc"

shairport_cfg config;

int config_lookup_non_empty_string(const config_t *cfg, const char *path, const char **value) {
    abort(); /* no config file */
}

void parse_audio_options(const char *stanza, uint32_t formats, uint32_t rates, uint32_t channels) {
    assert(strcmp(stanza, "blockaudio") == 0);
    assert(formats == (1U << SPS_FORMAT_S32_LE));
    assert(rates == (1U << SPS_RATE_48000));
    assert(channels == (1U << 2));
}

int32_t search_for_suitable_configuration(unsigned int channels, unsigned int rate, unsigned int fmt,
                                         int (*check)(unsigned int, unsigned int, unsigned int)) {
    assert(check == NULL);
    return CHANNELS_TO_ENCODED_FORMAT(channels) | RATE_TO_ENCODED_FORMAT(rate) |
           FORMAT_TO_ENCODED_FORMAT(fmt);
}

int _safe_socket_close(const char *filename, const int line, int *descriptor) {
    int rc = close(*descriptor);
    *descriptor = -1;
    return rc;
}

int main(int argc, char **argv) {
    assert(argc == 3);
    struct stat status;
    assert(lstat(argv[1], &status) == 0 && S_ISFIFO(status.st_mode));
    audio_output *backend = &audio_blockaudio;
    assert(backend->init(1, argv + 1) == 0);
    const int mismatch = !strcmp(argv[2], "s16");
    const int32_t fmt = backend->get_configuration(2, 48000,
        mismatch ? SPS_FORMAT_S16_LE : SPS_FORMAT_S32_LE);
    assert(backend->configure(fmt, NULL) == 0);
    assert(bytes_per_frame == (mismatch ? 4 : 8));
    assert(RATE_FROM_ENCODED_FORMAT(fmt) == 48000);
    assert(CHANNELS_FROM_ENCODED_FORMAT(fmt) == 2);
    assert(config.audio_backend_buffer_desired_length == 1.0);
    if (!strcmp(argv[2], "blocked")) {
        /* Intentionally exceed FIFO capacity. Python terminates this writer
         * mid-record while holding its own O_RDWR descriptor open. */
        static unsigned char large[2 << 20];
        backend->play(large, sizeof(large)/8, play_samples_are_timed, 7, 8);
        return 2;
    }
    unsigned char numbers[24];
    for (size_t i = 0; i < sizeof(numbers); i++) numbers[i] = i;
    sequence = UINT32_MAX - 1; /* exercise the real writer's sequence wrap */
    backend->play(numbers, 1, play_samples_are_untimed, 91, 93);
    backend->play(numbers, 3, play_samples_are_timed, UINT32_MAX, UINT64_MAX);
    backend->flush();
    backend->play(numbers, 2, play_samples_are_timed, 0, 0);
    /* A busy writer queues these markers into a single header. */
    pthread_mutex_lock(&record_lock);
    backend->flush();
    backend->stop();
    unlock_record();
    backend->play(numbers, 1, play_samples_are_timed, 77, 1234567890123ULL);
    backend->stop();
    backend->deinit();
    return 0;
}
