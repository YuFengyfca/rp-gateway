/* Fixed device-6 probe: parameters only by default, explicit bounded playback
 * mode requires one active cellular call, ADC2=DAC1 and the codec backend.
 * Never captures audio; kernel route evidence does not prove DSP acceptance.
 * Builds with upstream TinyALSA v2.0.0, hardware backend, plugins disabled.
 */
#define _POSIX_C_SOURCE 200809L
#include <tinyalsa/pcm.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sound/asound.h>
#include <sound/tlv.h>
#include <sys/ioctl.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static int guard(int active) {
    int fds[2];
    if (pipe(fds) != 0) return 0;
    pid_t pid = fork();
    if (pid < 0) { close(fds[0]); close(fds[1]); return 0; }
    if (pid == 0) {
        close(fds[0]);
        if (dup2(fds[1], STDOUT_FILENO) < 0) _exit(125);
        close(fds[1]);
        int nullfd = open("/dev/null", O_WRONLY);
        if (nullfd < 0 || dup2(nullfd, STDERR_FILENO) < 0) _exit(125);
        close(nullfd);
        if (setenv("CLASSPATH", "/data/local/tmp/phone-vendor-voip-probe.jar", 1) != 0) _exit(125);
        execl("/system/bin/timeout", "timeout", "5", "/system/bin/app_process",
              "/system/bin", "VendorVoipProbe", active ? "--check-active-call" : "--inspect", (char *)NULL);
        _exit(125);
    }
    close(fds[1]);
    char output[4096]; size_t used = 0; ssize_t count;
    while (used < sizeof(output) - 1 && (count = read(fds[0], output + used, sizeof(output) - 1 - used)) > 0)
        used += (size_t)count;
    close(fds[0]); output[used] = 0;
    int status = 0;
    if (waitpid(pid, &status, 0) != pid || !WIFEXITED(status) || WEXITSTATUS(status) != 0) return 0;
    return strcmp(output, active ? "{\"single_active_call\":true,\"audio_objects_created\":false,\"settings_written\":false}\n"
        : "{\"status\":\"idle_checked\",\"voip_state\":0,\"audio_objects_created\":false,\"settings_written\":false}\n") == 0;
}

static int idle_guard(void) { return guard(0); }

/* Only control metadata ioctls: never opens a PCM or changes a mixer value. */
static int speaker_gain_metadata(void) {
    int fd = open("/dev/snd/controlC0", O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 3;
    struct snd_ctl_card_info card = {0};
    struct snd_ctl_elem_info info = {0};
    info.id.iface = SNDRV_CTL_ELEM_IFACE_MIXER;
    const char *name = "SPKL Gain SPKL Playback Volume";
    memcpy(info.id.name, name, strlen(name) + 1);
    if (ioctl(fd, SNDRV_CTL_IOCTL_CARD_INFO, &card) != 0
        || memcmp(card.id, "sprdphonesc2730", sizeof("sprdphonesc2730")) != 0
        || ioctl(fd, SNDRV_CTL_IOCTL_ELEM_INFO, &info) != 0
        || info.type != SNDRV_CTL_ELEM_TYPE_INTEGER || info.count != 1) {
        close(fd); return 3;
    }
    unsigned int words[258] = {0};
    words[0] = info.id.numid;
    words[1] = sizeof(words) - sizeof(struct snd_ctl_tlv);
    int readable = (info.access & SNDRV_CTL_ELEM_ACCESS_TLV_READ) != 0;
    int obtained = readable && ioctl(fd, SNDRV_CTL_IOCTL_TLV_READ, words) == 0;
    close(fd);
    printf("{\"control\":\"SPKL Gain SPKL Playback Volume\",\"min\":%ld,\"max\":%ld,"
           "\"tlv_readable\":%s,\"tlv_obtained\":%s,\"settings_written\":false,\"audio_io_started\":false",
           info.value.integer.min, info.value.integer.max,
           readable ? "true" : "false", obtained ? "true" : "false");
    if (obtained && words[2] == SNDRV_CTL_TLVT_DB_SCALE && words[3] == 8) {
        printf(",\"db_scale_verified\":true,\"scale_min_centidb\":%d,\"scale_step_centidb\":%u,\"minimum_is_mute\":%s",
               (int32_t)words[4], words[5] & SNDRV_CTL_TLVD_DB_SCALE_MASK,
               (words[5] & SNDRV_CTL_TLVD_DB_SCALE_MUTE) ? "true" : "false");
    } else {
        printf(",\"db_scale_verified\":false");
    }
    puts("}");
    return 0;
}

static int status_has(const char *path, const char *needle) {
    FILE *file = fopen(path, "r");
    if (!file) return 0;
    char data[4096]; size_t count = fread(data, 1, sizeof(data) - 1, file);
    int failed = ferror(file); fclose(file); data[count] = 0;
    return !failed && count < sizeof(data) - 1 && strstr(data, needle) != NULL;
}

static int mixer_has(const char *control, const char *prefix, const char *value) {
    int fds[2];
    if (pipe(fds) != 0) return 0;
    pid_t pid = fork();
    if (pid < 0) { close(fds[0]); close(fds[1]); return 0; }
    if (pid == 0) {
        close(fds[0]);
        if (dup2(fds[1], STDOUT_FILENO) < 0) _exit(125);
        close(fds[1]);
        execl("/system/bin/timeout", "timeout", "1", "/system/bin/tinymix", control, (char *)NULL);
        _exit(125);
    }
    close(fds[1]); char data[1024]; size_t count = 0; ssize_t n;
    while (count < sizeof(data) - 1 && (n = read(fds[0], data + count, sizeof(data) - 1 - count)) > 0) count += (size_t)n;
    close(fds[0]); data[count] = 0; int status = 0;
    return waitpid(pid, &status, 0) == pid && WIFEXITED(status) && WEXITSTATUS(status) == 0
        && count < sizeof(data) - 1 && strncmp(data, prefix, strlen(prefix)) == 0
        && strstr(data + strlen(prefix), value) != NULL;
}

static int route_selected(void) {
    return mixer_has("VBC_MUX_ADC2", "VBC_MUX_ADC2: ", ">ADC_IN_DAC1 ")
        && mixer_has("S_VOIP_P_CODEC SWITCH", "S_VOIP_P_CODEC SWITCH: ", "On\n");
}

static int kernel_backend_connected(void) {
    const char *widget = "/sys/kernel/debug/asoc/sprdphone-sc2730/platform:sprd-routing-pcm/dapm/BE_IF_VOIP_CODEC_P";
    if (!status_has(widget, "BE_IF_VOIP_CODEC_P: On ")
        || !status_has(widget, "\n stream BE_DAI_VOIP_CODEC_P active\n")) return 0;
    FILE *file = fopen("/sys/kernel/debug/asoc/sprdphone-sc2730/FE_VOIP/state", "r");
    if (!file) return 0;
    char data[4096]; size_t count = fread(data, 1, sizeof(data) - 1, file);
    int failed = ferror(file); fclose(file); data[count] = 0;
    if (failed || count == sizeof(data) - 1
        || strncmp(data, "[FE_VOIP - Playback]\n", 21) != 0) return 0;
    char *capture = strstr(data, "[FE_VOIP - Capture]\n");
    if (!capture) return 0;
    *capture = 0;
    char *backends = strstr(data, "\nBackends:\n");
    return backends && strncmp(backends + 11, "- ", 2) == 0
        && !strstr(backends, "No active DSP links");
}

static double monotonic_seconds(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) return -1.0;
    return now.tv_sec + now.tv_nsec / 1e9;
}

static int tone_check(void) {
    if (!guard(1) || !route_selected()
        || !status_has("/proc/asound/card0/pcm5p/sub0/status", "state: RUNNING\n")
        || !status_has("/proc/asound/card0/pcm6p/sub0/status", "closed\n")) {
        puts("{\"status\":\"call_or_route_not_ready\",\"audio_io_started\":false}");
        return 2;
    }
    struct pcm_config config = { .channels = 1, .rate = 16000, .period_size = 640,
        .period_count = 2, .format = PCM_FORMAT_S16_LE, .start_threshold = 1280,
        .stop_threshold = 1280, .silence_threshold = 0 };
    struct pcm *pcm = pcm_open(0, 6, PCM_OUT | PCM_NONBLOCK | PCM_NORESTART, &config);
    if (!pcm || !pcm_is_ready(pcm)) {
        if (pcm) pcm_close(pcm);
        puts("{\"status\":\"pcm_open_failed\",\"audio_io_started\":false}");
        return 3;
    }
    if (pcm_prepare(pcm) != 0 || !kernel_backend_connected()) {
        pcm_close(pcm);
        puts("{\"status\":\"kernel_backend_not_connected\",\"samples_submitted\":0,\"audio_io_attempted\":true,\"backend_connection_verified\":false}");
        return 3;
    }
    int16_t samples[640]; unsigned int written = 0; int failed = 0;
    double start = monotonic_seconds(), last_route = start;
    if (start < 0 || !route_selected()) failed = 1;
    while (!failed && written < 48000) {
        double now = monotonic_seconds();
        if (now < 0 || now - start > 5.0 || !status_has("/proc/asound/card0/pcm5p/sub0/status", "state: RUNNING\n")) { failed = 1; break; }
        if (now - last_route > 0.25) {
            if (!route_selected() || !kernel_backend_connected()) { failed = 1; break; }
            last_route = now;
        }
        unsigned int count = 48000 - written; if (count > 640) count = 640;
        for (unsigned int i = 0; i < count; i++) {
            unsigned int frame = written + i;
            double hz = frame < 16000 ? 440.0 : frame < 32000 ? 0.0 : 660.0;
            samples[i] = hz == 0.0 ? 0 : (int16_t)(sin(2.0 * 3.141592653589793 * hz * frame / 16000.0) * 3000.0);
        }
        int n = pcm_writei(pcm, samples, count);
        if (n > 0 && (unsigned int)n <= count) written += (unsigned int)n;
        else if (n == 0 || (n < 0 && errno == EAGAIN)) {
            struct timespec pause = {0, 2000000}; nanosleep(&pause, NULL);
        } else failed = 1;
    }
    if (!failed && written == 48000) {
        // Allow the final <=80 ms buffer to play; no claim that it drained.
        struct timespec pause = {0, 120000000}; nanosleep(&pause, NULL);
    }
    pcm_close(pcm);
    volatile int16_t *clear = samples;
    for (unsigned int i = 0; i < 640; i++) clear[i] = 0;
    printf("{\"status\":\"%s\",\"samples_submitted\":%u,\"audio_io_attempted\":true,"
        "\"backend_connection_observed\":true,\"dsp_acceptance_verified\":false,"
        "\"playback_drained_verified\":false,\"remote_audible_verified\":false,\"audio_saved\":false}\n",
        !failed && written == 48000 ? "tone_submitted" : "tone_failed", written);
    return !failed && written == 48000 ? 0 : 3;
}

static int query(unsigned int device, unsigned int flags, const char *direction) {
    if (!idle_guard()) return 2;
    struct pcm_params *params = pcm_params_get(0, device, flags | PCM_NONBLOCK);
    if (!params) {
        printf("{\"direction\":\"%s\",\"parameters_read\":false,\"audio_io_started\":false}\n", direction);
        return 3;
    }
    int s16 = pcm_params_format_test(params, PCM_FORMAT_S16_LE);
    printf("{\"direction\":\"%s\",\"parameters_read\":true,\"rate_min\":%u,\"rate_max\":%u,"
           "\"channels_min\":%u,\"channels_max\":%u,\"period_min\":%u,\"period_max\":%u,"
           "\"periods_min\":%u,\"periods_max\":%u,\"s16_le_allowed\":%s,\"audio_io_started\":false}\n",
           direction, pcm_params_get_min(params, PCM_PARAM_RATE), pcm_params_get_max(params, PCM_PARAM_RATE),
           pcm_params_get_min(params, PCM_PARAM_CHANNELS), pcm_params_get_max(params, PCM_PARAM_CHANNELS),
           pcm_params_get_min(params, PCM_PARAM_PERIOD_SIZE), pcm_params_get_max(params, PCM_PARAM_PERIOD_SIZE),
           pcm_params_get_min(params, PCM_PARAM_PERIODS), pcm_params_get_max(params, PCM_PARAM_PERIODS),
           s16 ? "true" : "false");
    pcm_params_free(params);
    return 0;
}

int main(int argc, char **argv) {
    if (argc == 2 && strcmp(argv[1], "--build-info") == 0) {
        puts("{\"tool\":\"fixed_voip6_parameters\",\"tinyalsa_commit\":\"1c5fb68ced57d838f2b7ecd0c00bc1fefc9ab60d\",\"audio_io_started\":false}");
        return 0;
    }
    if (argc == 2 && strcmp(argv[1], "--consented-3s-voip6-dac1-test") == 0 && getuid() == 0) {
        alarm(10); return tone_check();
    }
    if (argc != 2 || getuid() != 0) return 2;
    if (strcmp(argv[1], "--speaker-gain-metadata") == 0) {
        alarm(5); return speaker_gain_metadata();
    }
    int voice_capture = strcmp(argv[1], "--idle-voice-capture-parameters") == 0;
    if (!voice_capture && strcmp(argv[1], "--idle-parameters") != 0) return 2;
    alarm(20);
    int result;
    if (voice_capture) result = query(9, PCM_IN, "voice_capture_pcm9");
    else {
        result = query(6, PCM_OUT, "playback");
        if (result == 0) result = query(6, PCM_IN, "capture");
    }
    int clean = idle_guard();
    printf("{\"pcm_closed_after\":%s,\"settings_written\":false,\"audio_io_started\":false,\"duplex_voice_verified\":false}\n", clean ? "true" : "false");
    if (!clean) return 4;
    return result;
}
