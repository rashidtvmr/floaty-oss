#include "transcribe.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void json_text(const char *s) {
    putchar('"');
    for (; *s; ++s) {
        unsigned char c = (unsigned char)*s;
        if (c == '"' || c == '\\') { putchar('\\'); putchar(c); }
        else if (c >= 0x20) putchar(c);
    }
    putchar('"');
}
static void event(const char *type, const char *text) {
    printf("{\"type\":\""); fputs(type, stdout); printf("\",\"text\":");
    json_text(text); puts("}"); fflush(stdout);
}

static int finish_turn(struct transcribe_session *s) {
    if (transcribe_stream_finalize(s, NULL) != TRANSCRIBE_OK) return 0;
    struct transcribe_stream_text text;
    transcribe_stream_text_init(&text);
    if (transcribe_stream_get_text(s, &text) != TRANSCRIBE_OK) return 0;
    if (text.full_text && *text.full_text) {
        event("final", text.full_text);
        event("checkpoint", "");
    }
    return 1;
}

int main(int argc, char **argv) {
    int check = argc == 4 && !strcmp(argv[1], "--check") && !strcmp(argv[2], "--model");
    if (!check && (argc != 3 || strcmp(argv[1], "--model"))) {
        fputs("usage: socket_stream_transcribe [--check] --model MODEL.gguf\n", stderr); return 2;
    }
    const char *model_path = check ? argv[3] : argv[2];
    struct transcribe_session *s = NULL;
    if (transcribe_open(model_path, NULL, NULL, &s) != TRANSCRIBE_OK) {
        event("error", "Unable to initialize bundled transcription model."); return 1;
    }
    struct transcribe_capabilities caps; transcribe_capabilities_init(&caps);
    if (transcribe_model_get_capabilities(transcribe_get_model(s), &caps) != TRANSCRIBE_OK || !caps.supports_streaming ||
        transcribe_stream_begin(s, NULL, NULL) != TRANSCRIBE_OK) {
        event("error", "Bundled model does not support streaming."); transcribe_session_free(s); return 1;
    }
    if (check) { transcribe_session_free(s); return 0; }
    event("ready", "");
    unsigned char bytes[3200];
    unsigned turn_samples = 0, quiet_samples = 0;
    int status = 0;
    for (;;) {
        size_t n = fread(bytes, 1, sizeof bytes, stdin);
        if (!n) break;
        if (n % 2) { event("error", "PCM input ended with an incomplete sample."); status = 1; break; }
        float pcm[1600];
        float energy = 0;
        for (size_t i=0; i<n/2; ++i) { int16_t v=(int16_t)(bytes[2*i] | ((unsigned)bytes[2*i+1]<<8)); pcm[i]=(float)v/32768.0f; energy += pcm[i]*pcm[i]; }
        // A small energy gate bounds silence and memory; this is not diarization.
        int quiet = energy < 0.000025f * (float)(n/2);
        if (quiet && !turn_samples) continue;
        turn_samples += (unsigned)(n/2);
        quiet_samples = quiet ? quiet_samples + (unsigned)(n/2) : 0;
        struct transcribe_stream_update u; transcribe_stream_update_init(&u);
        if (transcribe_stream_feed(s, pcm, (int)(n/2), &u) != TRANSCRIBE_OK) { event("error", "Transcription failed."); status=1; break; }
        struct transcribe_stream_text t; transcribe_stream_text_init(&t);
        if (transcribe_stream_get_text(s, &t) == TRANSCRIBE_OK && t.full_text) {
            if (u.result_changed && *t.full_text) event("partial", t.full_text);
        }
        if (quiet_samples >= 16000U || turn_samples >= 16000U * 20U) {
            if (!finish_turn(s) || transcribe_stream_begin(s, NULL, NULL) != TRANSCRIBE_OK) {
                event("error", "Could not complete the speech segment."); status = 1; break;
            }
            turn_samples = quiet_samples = 0;
        }
    }
    if (!status && ferror(stdin)) { event("error", "Unable to read PCM input."); status=1; }
    if (!status && turn_samples && !finish_turn(s)) {
        event("error", "Transcription finalization failed."); status = 1;
    }
    transcribe_session_free(s); return status;
}
