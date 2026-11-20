#include <alsa/asoundlib.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

enum { RATE = 16000, SECONDS = 5, BLOCK = 640, CHANNELS = 2 };

static void le32(unsigned char *out, uint32_t n)
{
    for (int i = 0; i < 4; ++i)
        out[i] = (unsigned char)(n >> (8 * i));
}

static int wav_header(FILE *out)
{
    unsigned char header[44] = {0};
    const uint32_t bytes = RATE * SECONDS * 2;

    memcpy(header, "RIFF", 4);
    le32(header + 4, 36 + bytes);
    memcpy(header + 8, "WAVEfmt ", 8);
    le32(header + 16, 16);
    header[20] = 1;                   /* PCM */
    header[22] = 1;                   /* 单声道 */
    le32(header + 24, RATE);
    le32(header + 28, RATE * 2);
    header[32] = 2;                   /* 每帧 2 字节 */
    header[34] = 16;                  /* 每个采样 16 bit */
    memcpy(header + 36, "data", 4);
    le32(header + 40, bytes);

    return fwrite(header, 1, sizeof(header), out) == sizeof(header);
}

int main(int argc, char **argv)
{
    if (argc != 2 || (strcmp(argv[1], "0") && strcmp(argv[1], "1"))) {
        fprintf(stderr, "Usage: %s 0|1\n", argv[0]);
        return 1;
    }

    int mic = argv[1][0] - '0';
    snd_pcm_t *pcm = NULL;
    FILE *out = NULL;
    int result = 1;

    int rc = snd_pcm_open(&pcm, "hw:0,0", SND_PCM_STREAM_CAPTURE, 0);
    if (rc < 0) goto alsa_error;

    rc = snd_pcm_set_params(pcm, SND_PCM_FORMAT_S16_LE,
                            SND_PCM_ACCESS_RW_INTERLEAVED, CHANNELS,
                            RATE, 0, 500000);
    if (rc < 0) goto alsa_error;

    out = fopen("mic.wav.part", "wb");
    if (!out || !wav_header(out)) {
        perror("write WAV header");
        goto done;
    }

    printf("recording 5 s, channel=%d\n", mic);

    rc = snd_pcm_start(pcm);
    if (rc < 0)
    {
        fprintf(stderr, "snd_pcm_start: %s (%d)\n", snd_strerror(rc), rc);
        goto done;
    }

    for (int left = RATE * SECONDS; left > 0;) {
        int16_t stereo[BLOCK * CHANNELS];
        int16_t mono[BLOCK];
        int want = left < BLOCK ? left : BLOCK;

        snd_pcm_sframes_t got = snd_pcm_readi(pcm, stereo, want);
        if (got < 0) {
            rc = (int)got;
            goto alsa_error;
        }
        if (got == 0) {
            fprintf(stderr, "ALSA returned zero frames\n");
            goto done;
        }

        for (snd_pcm_sframes_t i = 0; i < got; ++i)
            mono[i] = stereo[i * CHANNELS + mic];

        if (fwrite(mono, sizeof(mono[0]), got, out) != (size_t)got) {
            perror("write PCM");
            goto done;
        }
        left -= (int)got;
    }

    rc = fclose(out);
    out = NULL;
    if (rc != 0 || rename("mic.wav.part", "mic.wav") != 0) {
        perror("finish mic.wav");
        goto done;
    }

    puts("mic.wav completed");
    result = 0;
    goto done;

alsa_error:
    fprintf(stderr, "ALSA: %s (%d)\n", snd_strerror(rc), rc);
done:
    if (out) fclose(out);
    if (pcm) snd_pcm_close(pcm);
    return result;
}
