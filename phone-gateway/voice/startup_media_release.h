/* Included after the fixed capture admission helpers. No writes/audio opens. */
#ifndef ORIGINAL_SIM_STARTUP_MEDIA_RELEASE_H
#define ORIGINAL_SIM_STARTUP_MEDIA_RELEASE_H
static int startup_app_text(const char *name, char *out, size_t size) {
    char directory[192], path[256]; struct stat st, after;
    snprintf(directory, sizeof(directory), "/data/user/0/com.callagent.gateway/files/native-call-assets/%s", call_attempt);
    if (lstat(directory, &st) || !S_ISDIR(st.st_mode) || st.st_uid != 10145 ||
        (st.st_mode & 07777) != 0700) return -EPERM;
    snprintf(path, sizeof(path), "%s/%s", directory, name);
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) return errno == ENOENT ? 0 : -errno;
    int result = -EPERM;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_uid != 10145 || st.st_nlink != 1 ||
        (st.st_mode & 07777) != 0600 || st.st_size <= 0 || (uint64_t)st.st_size >= size) goto done;
    ssize_t n;
    do { n = read(fd, out, size - 1); } while (n < 0 && errno == EINTR);
    if (n != st.st_size || fstat(fd, &after) || after.st_size != st.st_size ||
        after.st_ino != st.st_ino || after.st_dev != st.st_dev || memchr(out, 0, (size_t)n)) goto done;
    out[n] = 0; result = 1;
done:
    close(fd); return result;
}
static int startup_active_time(const char *text, const char *attempt, uint64_t now, uint64_t *active) {
    char expected[112]; unsigned long long stamp; int used = 0;
    if (!preparing_nonce(attempt) || !text || !active || now == UINT64_MAX ||
        sscanf(text, "%32[0-9a-f]\nactiveBootMs=%llu\n%n", expected, &stamp, &used) != 2 ||
        used != (int)strlen(text) || strcmp(expected, attempt) || !stamp || stamp > now || now - stamp > 65000U) return -ESTALE;
    snprintf(expected, sizeof(expected), "%s\nactiveBootMs=%llu\n", attempt, stamp);
    if (strcmp(expected, text)) return -EPERM;
    *active = stamp; return 0;
}
static int startup_release_gate(struct startup_audio_buffer *buffer) {
    char path[256], text[128], expected[40], directory[192]; struct stat st;
    snprintf(path, sizeof(path), "/data/user/0/com.callagent.gateway/files/native-call-assets/%s/stop", call_attempt);
    if (!lstat(path, &st) || errno != ENOENT) return -ECANCELED;
    int result = startup_app_text("media-release", text, sizeof(text));
    if (result <= 0) return result;
    snprintf(expected, sizeof(expected), "%s\n", call_attempt);
    if (strcmp(text, expected)) return -EPERM;
    snprintf(directory, sizeof(directory), "/data/local/tmp/original-sim-native-voice/%s", call_attempt);
    if (!preparing_directory(directory) || !preparing_directory("/data/local/tmp/original-sim-call.lock")) return -EPERM;
    snprintf(path, sizeof(path), "%s/owner", directory);
    if (preparing_private_text(path, text, sizeof(text)) || strcmp(text, call_attempt) ||
        preparing_private_text("/data/local/tmp/original-sim-call.lock/owner", text, sizeof(text)) || strcmp(text, call_attempt) ||
        dump_text("/sys/module/original_sim_call/parameters/attempt_id", text, sizeof(text)) || strcmp(text, call_attempt)) return -EPERM;
    result = startup_app_text("cellular-active", text, sizeof(text));
    if (result != 1) return result ? result : -ESTALE;
    uint64_t now = preparing_boot_ms(), active = 0;
    result = startup_active_time(text, call_attempt, now, &active); if (result) return result;
    /* A callback is a cropping hint, not proof of media. Preserve 100ms of
     * preroll plus the complete two-period hardware ring around its timestamp.
     * Use BOOTTIME on both sides; never compare to MONOTONIC as if identical. */
    uint64_t keep = (now - active) * (STARTUP_AUDIO_RATE / 1000U) +
                    STARTUP_AUDIO_RATE / 10U + STARTUP_AUDIO_PERIOD * 2U;
    if (keep > STARTUP_AUDIO_CAPACITY) keep = STARTUP_AUDIO_CAPACITY;
    result = startup_audio_select_tail(buffer, (unsigned)keep); if (result) return result;
    struct startup_audio_stats stats;
    result = startup_audio_get_stats(buffer, &stats); if (result) return result;
    printf("{\"phase\":\"native-startup-media-released\",\"bootMs\":%llu,\"activeBootMs\":%llu,\"keptFrames\":%u,\"boundaryTrimmedFrames\":%llu,\"overwrittenFrames\":%llu}\n",
           (unsigned long long)now, (unsigned long long)active, stats.queued_frames,
           (unsigned long long)stats.boundary_trimmed_frames, (unsigned long long)stats.overwritten_frames);
    fflush(stdout); return 1;
}
#endif
