// SPDX-License-Identifier: GPL-2.0
/* Root-only, finite playback for the dedicated RemoteSIMVoice endpoint.
 * Preparing this tool does not authorize installing/running it on a phone.
 * No capture, mixer changes, dialling, retry after XRUN, or fallback device.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/sysmacros.h>
#endif
#include <sound/asound.h>
#include "voice_pcm_socket.h"

#ifdef __linux__
/* Fixed ARM64 Linux 4.14 userspace ABI, independent of the host test mocks. */
_Static_assert(sizeof(struct snd_pcm_hw_params) == 608, "HW_PARAMS ABI");
_Static_assert(sizeof(struct snd_pcm_sw_params) == 136, "SW_PARAMS ABI");
_Static_assert(sizeof(struct snd_pcm_info) == 288, "INFO ABI");
_Static_assert(sizeof(struct snd_xferi) == 24, "WRITEI ABI");
_Static_assert(sizeof(struct snd_pcm_status) == 152, "STATUS ABI");
_Static_assert(sizeof(struct snd_ctl_card_info) == 376, "CARD_INFO ABI");
_Static_assert(offsetof(struct snd_xferi, buf) == 8, "WRITEI pointer ABI");
_Static_assert(offsetof(struct snd_xferi, frames) == 16, "WRITEI frames ABI");
_Static_assert(SNDRV_PCM_IOCTL_INFO == 0x81204101UL, "INFO ioctl");
_Static_assert(SNDRV_PCM_IOCTL_HW_REFINE == 0xc2604110UL, "HW_REFINE ioctl");
_Static_assert(SNDRV_PCM_IOCTL_HW_PARAMS == 0xc2604111UL, "HW_PARAMS ioctl");
_Static_assert(SNDRV_PCM_IOCTL_SW_PARAMS == 0xc0884113UL, "SW_PARAMS ioctl");
_Static_assert(SNDRV_PCM_IOCTL_WRITEI_FRAMES == 0x40184150UL, "WRITEI ioctl");
_Static_assert(SNDRV_PCM_IOCTL_HW_FREE == 0x4112UL, "HW_FREE ioctl");
_Static_assert(SNDRV_PCM_IOCTL_PREPARE == 0x4140UL, "PREPARE ioctl");
_Static_assert(SNDRV_PCM_IOCTL_DROP == 0x4143UL, "DROP ioctl");
_Static_assert(SNDRV_PCM_IOCTL_DRAIN == 0x4144UL, "DRAIN ioctl");
_Static_assert(SNDRV_PCM_IOCTL_STATUS == 0x80984120UL, "STATUS ioctl");
_Static_assert(SNDRV_CTL_IOCTL_CARD_INFO == 0x81785501UL, "CARD_INFO ioctl");
#endif

#define VOICE_RATE 16000U
#include "voice_session_limits.h"
#define VOICE_PERIOD 320U
#define VOICE_BUFFER 1280U
#define VOICE_MAX_FRAMES 48000U
#define VOICE_STREAM_MAX_FRAMES VOICE_PROFILE_STREAM_FRAMES
#define VOICE_LIMIT_MS VOICE_PROFILE_HELPER_MS
#define VOICE_INPUT_GAP_MS 250U
#define VOICE_FIRST_INPUT_MS 2000U
#define VOICE_FILE_LIMIT (128U * 1024U)

struct voice_report {
	unsigned int accepted_frames;
	uint64_t elapsed_ms;
	int cleanup_error;
	bool drained;
};
struct voice_wave {
	const unsigned char *data;
	unsigned int frames;
};
struct voice_source {
	void *context;
	unsigned int frames;
	int (*read)(void *, unsigned int, const unsigned char **, unsigned int *, uint64_t);
};
static volatile sig_atomic_t stop_requested;

static uint16_t voice_le16(const unsigned char *p)
{
	return (uint16_t)p[0] | (uint16_t)p[1] << 8;
}

static uint32_t voice_le32(const unsigned char *p)
{
	return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static int voice_parse_wave(const unsigned char *file, size_t bytes, struct voice_wave *wave)
{
	size_t offset = 12;
	unsigned int chunks = 0;
	bool format = false, data = false;

	if (!wave)
		return -EINVAL;
	memset(wave, 0, sizeof(*wave));
	if (!file || bytes < 44 || bytes > VOICE_FILE_LIMIT || memcmp(file, "RIFF", 4) ||
	    memcmp(file + 8, "WAVE", 4) || voice_le32(file + 4) != bytes - 8)
		return -EINVAL;
	while (offset < bytes && ++chunks <= 32) {
		uint32_t length;
		size_t next;
		const unsigned char *chunk;

		if (bytes - offset < 8)
			return -EINVAL;
		chunk = file + offset;
		length = voice_le32(chunk + 4);
		if (length > bytes - offset - 8)
			return -EINVAL;
		next = offset + 8 + length;
		if (length & 1) {
			if (next == bytes)
				return -EINVAL;
			next++;
		}
		if (!memcmp(chunk, "fmt ", 4)) {
			const unsigned char *f = chunk + 8;

			if (format || length < 16 || voice_le16(f) != 1 || voice_le16(f + 2) != 1 ||
			    voice_le32(f + 4) != VOICE_RATE || voice_le32(f + 8) != VOICE_RATE * 2 ||
			    voice_le16(f + 12) != 2 || voice_le16(f + 14) != 16)
				return -EINVAL;
			format = true;
		} else if (!memcmp(chunk, "data", 4)) {
			if (!format || data || !length || (length & 1) ||
			    length / 2 > VOICE_MAX_FRAMES || (length / 2) % VOICE_PERIOD)
				return -EINVAL;
			wave->data = chunk + 8;
			wave->frames = length / 2;
			data = true;
		}
		offset = next;
	}
	return offset == bytes && format && data ? 0 : -EINVAL;
}

static void voice_mask(struct snd_pcm_hw_params *params, unsigned int key, unsigned int value)
{
	struct snd_mask *mask = &params->masks[key - SNDRV_PCM_HW_PARAM_FIRST_MASK];

	memset(mask, 0, sizeof(*mask));
	mask->bits[value / 32] = 1U << (value % 32);
}

static void voice_interval(struct snd_pcm_hw_params *params, unsigned int key, unsigned int value)
{
	struct snd_interval *interval = &params->intervals[key - SNDRV_PCM_HW_PARAM_FIRST_INTERVAL];

	memset(interval, 0, sizeof(*interval));
	interval->min = interval->max = value;
	interval->integer = 1;
}

static void voice_hw_params(struct snd_pcm_hw_params *params)
{
	unsigned int i;

	memset(params, 0, sizeof(*params));
	for (i = 0; i < sizeof(params->masks) / sizeof(params->masks[0]); i++)
		memset(&params->masks[i], 0xff, sizeof(params->masks[i]));
	for (i = 0; i < sizeof(params->intervals) / sizeof(params->intervals[0]); i++)
		params->intervals[i].max = UINT_MAX;
	params->rmask = UINT_MAX;
	voice_mask(params, SNDRV_PCM_HW_PARAM_ACCESS, SNDRV_PCM_ACCESS_RW_INTERLEAVED);
	voice_mask(params, SNDRV_PCM_HW_PARAM_FORMAT, SNDRV_PCM_FORMAT_S16_LE);
	voice_mask(params, SNDRV_PCM_HW_PARAM_SUBFORMAT, SNDRV_PCM_SUBFORMAT_STD);
	voice_interval(params, SNDRV_PCM_HW_PARAM_SAMPLE_BITS, 16);
	voice_interval(params, SNDRV_PCM_HW_PARAM_FRAME_BITS, 16);
	voice_interval(params, SNDRV_PCM_HW_PARAM_CHANNELS, 1);
	voice_interval(params, SNDRV_PCM_HW_PARAM_RATE, VOICE_RATE);
	voice_interval(params, SNDRV_PCM_HW_PARAM_PERIOD_SIZE, VOICE_PERIOD);
	voice_interval(params, SNDRV_PCM_HW_PARAM_PERIOD_BYTES, VOICE_PERIOD * 2);
	voice_interval(params, SNDRV_PCM_HW_PARAM_PERIODS, 4);
	voice_interval(params, SNDRV_PCM_HW_PARAM_BUFFER_SIZE, VOICE_BUFFER);
	voice_interval(params, SNDRV_PCM_HW_PARAM_BUFFER_BYTES, VOICE_BUFFER * 2);
}

static uint64_t voice_now(void)
{
	struct timespec now;

	if (clock_gettime(CLOCK_MONOTONIC, &now))
		return UINT64_MAX;
	return (uint64_t)now.tv_sec * 1000 + (uint64_t)now.tv_nsec / 1000000;
}

static int voice_deadline(uint64_t deadline)
{
	uint64_t now;

	if (stop_requested)
		return stop_requested == SIGALRM ? -ETIMEDOUT : -ECANCELED;
	now = voice_now();
	return now == UINT64_MAX ? -EIO : now >= deadline ? -ETIMEDOUT : 0;
}

/* accepted is separate from deadline failure: successful HW_PARAMS that ran
 * late still owns hardware resources and must be followed by HW_FREE.
 */
static int voice_ioctl(int fd, unsigned long request, void *arg, uint64_t deadline, bool *accepted)
{
	int ret, late;

	*accepted = false;
	ret = voice_deadline(deadline);
	if (ret)
		return ret;
	ret = ioctl(fd, request, arg);
	ret = ret < 0 ? -errno : 0;
	*accepted = !ret;
	late = voice_deadline(deadline);
	return late ? late : ret;
}

static int voice_wait(int fd, uint64_t deadline, bool draining)
{
	struct pollfd event = { .fd = fd, .events = POLLOUT };
	int ret = voice_deadline(deadline);

	if (ret)
		return ret;
	ret = poll(&event, 1, 20);
	if (ret < 0)
		return errno == EINTR ? 0 : -errno;
	if (event.revents & (POLLNVAL | POLLHUP))
		return -ENODEV;
	if (!draining && (event.revents & POLLERR))
		return -EPIPE;
	if (draining) {
		struct timespec pause = { .tv_sec = 0, .tv_nsec = 1000000 };

		nanosleep(&pause, NULL);
	}
	return voice_deadline(deadline);
}

static int voice_play_source(int fd, const struct voice_source *source, struct voice_report *report)
{
	struct snd_pcm_hw_params hardware;
	struct snd_pcm_sw_params software;
	struct snd_pcm_status status;
	uint64_t start = voice_now(), deadline;
	bool configured = false, prepare_attempted = false, accepted;
	int ret;

	if (!report)
		return -EINVAL;
	memset(report, 0, sizeof(*report));
	if (!source || !source->read || !source->frames || source->frames > VOICE_STREAM_MAX_FRAMES ||
	    source->frames % VOICE_PERIOD || start == UINT64_MAX || start > UINT64_MAX - VOICE_LIMIT_MS)
		return -EINVAL;
	deadline = start + VOICE_LIMIT_MS;
	voice_hw_params(&hardware);
	ret = voice_ioctl(fd, SNDRV_PCM_IOCTL_HW_REFINE, &hardware, deadline, &accepted);
	if (ret)
		goto out;
	ret = voice_ioctl(fd, SNDRV_PCM_IOCTL_HW_PARAMS, &hardware, deadline, &configured);
	if (ret)
		goto out;
	memset(&software, 0, sizeof(software));
	software.period_step = 1;
	software.avail_min = VOICE_PERIOD;
	software.xfer_align = 1;
	software.start_threshold = VOICE_BUFFER;
	software.stop_threshold = VOICE_BUFFER;
	software.boundary = VOICE_BUFFER;
	while (software.boundary <= ((unsigned long)LONG_MAX - VOICE_BUFFER) / 2)
		software.boundary *= 2;
	software.proto = SNDRV_PCM_VERSION;
	ret = voice_ioctl(fd, SNDRV_PCM_IOCTL_SW_PARAMS, &software, deadline, &accepted);
	if (ret)
		goto out;
	prepare_attempted = true;
	ret = voice_ioctl(fd, SNDRV_PCM_IOCTL_PREPARE, NULL, deadline, &accepted);
	if (ret)
		goto out;
	while (report->accepted_frames < source->frames) {
		struct snd_xferi transfer;
		const unsigned char *data = NULL;
		unsigned int left = source->frames - report->accepted_frames, available = 0;

		ret = source->read(source->context, report->accepted_frames, &data, &available, deadline);
		if (ret) {
			if (ret > 0)
				ret = -EIO;
			goto out;
		}
		if (!data || !available || available > VOICE_PERIOD || available > left) {
			ret = -EIO;
			goto out;
		}

		memset(&transfer, 0, sizeof(transfer));
		transfer.buf = (void *)data;
		transfer.frames = available;
		ret = voice_ioctl(fd, SNDRV_PCM_IOCTL_WRITEI_FRAMES, &transfer, deadline, &accepted);
		if (accepted && transfer.result > 0 && (unsigned long)transfer.result <= transfer.frames)
			report->accepted_frames += (unsigned int)transfer.result;
		if (ret && ret != -EAGAIN && ret != -EINTR)
			goto out;
		if (!ret && transfer.result > 0) {
			if ((unsigned long)transfer.result > transfer.frames) {
				ret = -EIO;
				goto out;
			}
			continue;
		}
		if (!ret && transfer.result < 0 && transfer.result != -EAGAIN && transfer.result != -EINTR) {
			ret = (int)transfer.result;
			goto out;
		}
		ret = voice_wait(fd, deadline, false);
		if (ret)
			goto out;
	}
	/* The fixed 4.14 implementation returns EAGAIN for every nonblocking
	 * DRAIN, even after SETUP. Issue it once, then observe STATUS; repeated
	 * DRAIN calls would also hide an existing XRUN by changing it to SETUP.
	 */
	memset(&status, 0, sizeof(status));
	ret = voice_ioctl(fd, SNDRV_PCM_IOCTL_STATUS, &status, deadline, &accepted);
	if (ret)
		goto out;
	if (status.state != SNDRV_PCM_STATE_PREPARED && status.state != SNDRV_PCM_STATE_RUNNING) {
		ret = status.state == SNDRV_PCM_STATE_XRUN ? -EPIPE : -EBADFD;
		goto out;
	}
	ret = voice_ioctl(fd, SNDRV_PCM_IOCTL_DRAIN, NULL, deadline, &accepted);
	if (ret && ret != -EAGAIN)
		goto out;
	for (;;) {
		memset(&status, 0, sizeof(status));
		ret = voice_ioctl(fd, SNDRV_PCM_IOCTL_STATUS, &status, deadline, &accepted);
		if (ret)
			break;
		if (status.state == SNDRV_PCM_STATE_SETUP) {
			report->drained = true;
			break;
		}
		if (status.state != SNDRV_PCM_STATE_DRAINING) {
			ret = status.state == SNDRV_PCM_STATE_XRUN ? -EPIPE : -EBADFD;
			break;
		}
		ret = voice_wait(fd, deadline, true);
		if (ret)
			break;
	}
out:
	if (prepare_attempted && !report->drained && ioctl(fd, SNDRV_PCM_IOCTL_DROP, NULL) < 0 && errno != EBADFD)
		report->cleanup_error = -errno;
	if (configured && ioctl(fd, SNDRV_PCM_IOCTL_HW_FREE, NULL) < 0 && !report->cleanup_error)
		report->cleanup_error = -errno;
	report->elapsed_ms = voice_now() - start;
	return ret ? ret : report->cleanup_error;
}

static int voice_wave_read(void *context, unsigned int offset, const unsigned char **data,
			   unsigned int *frames, uint64_t deadline)
{
	const struct voice_wave *wave = context;
	unsigned int left;
	int ret = voice_deadline(deadline);

	if (ret)
		return ret;
	if (offset >= wave->frames)
		return -EINVAL;
	left = wave->frames - offset;
	*data = wave->data + offset * 2;
	*frames = left < VOICE_PERIOD ? left : VOICE_PERIOD;
	return 0;
}

static int voice_play_fd(int fd, const struct voice_wave *wave, struct voice_report *report)
{
	struct voice_source source;

	if (!wave || !wave->data || !wave->frames || wave->frames > VOICE_MAX_FRAMES ||
	    wave->frames % VOICE_PERIOD) {
		if (report)
			memset(report, 0, sizeof(*report));
		return -EINVAL;
	}
	source = (struct voice_source) { .context = (void *)wave, .frames = wave->frames, .read = voice_wave_read };
	return voice_play_source(fd, &source, report);
}

#ifndef VOICE_PCM_TEST
struct voice_stream {
	int fd;
	unsigned int start, loaded;
	unsigned char data[VOICE_PERIOD * 2];
};

static int voice_stream_read(void *context, unsigned int offset, const unsigned char **data,
			     unsigned int *frames, uint64_t deadline)
{
	struct voice_stream *stream = context;
	size_t filled = 0;
	uint64_t gap = voice_now();
	unsigned int allowance = stream->loaded ? VOICE_INPUT_GAP_MS : VOICE_FIRST_INPUT_MS;
	int ret;

	if (gap == UINT64_MAX || gap > UINT64_MAX - allowance)
		return -EIO;
	gap += allowance;
	if (deadline > gap)
		deadline = gap;
	if (offset < stream->start || offset > stream->start + stream->loaded)
		return -EINVAL;
	if (offset == stream->start + stream->loaded) {
		while (filled < sizeof(stream->data)) {
			ssize_t got;
			struct pollfd event = { .fd = stream->fd, .events = POLLIN };

			ret = voice_deadline(deadline);
			if (ret)
				return ret;
			got = read(stream->fd, stream->data + filled, sizeof(stream->data) - filled);
			if (got > 0) {
				filled += (size_t)got;
				continue;
			}
			if (!got)
				return -ENODATA;
			if (errno == EINTR)
				continue;
			if (errno != EAGAIN)
				return -errno;
			ret = poll(&event, 1, 20);
			if (ret < 0 && errno != EINTR)
				return -errno;
			if (event.revents & (POLLNVAL | POLLERR))
				return -EIO;
			/* HUP may still carry a final period. read() drains it or
			 * returns EOF; never pad missing network input with audio.
			 */
		}
		stream->start = offset;
		stream->loaded = VOICE_PERIOD;
	}
	ret = voice_deadline(deadline);
	if (ret)
		return ret;
	*data = stream->data + (offset - stream->start) * 2;
	*frames = stream->loaded - (offset - stream->start);
	return 0;
}

static int voice_read_text(const char *path, char *buffer, size_t capacity)
{
	int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
	ssize_t bytes;

	if (fd < 0)
		return -errno;
	bytes = read(fd, buffer, capacity - 1);
	close(fd);
	if (bytes <= 0 || (size_t)bytes == capacity - 1)
		return -EIO;
	buffer[bytes] = 0;
	while (bytes && (buffer[bytes - 1] == '\n' || buffer[bytes - 1] == '\r'))
		buffer[--bytes] = 0;
	return 0;
}

static int voice_target(unsigned int card, const char *attempt, dev_t *expected)
{
	char path[160], value[96], extra;
	unsigned int major_number, minor_number, i;
	int ret;

	if (!card || card > 31 || strlen(attempt) != 32)
		return -EINVAL;
	for (i = 0; i < 32; i++)
		if (!((attempt[i] >= '0' && attempt[i] <= '9') || (attempt[i] >= 'a' && attempt[i] <= 'f')))
			return -EINVAL;
	ret = voice_read_text("/sys/module/" VOICE_PROFILE_MODULE_NAME "/parameters/attempt_id", value, sizeof(value));
	if (ret || strcmp(value, attempt))
		return ret ? ret : -ESTALE;
	ret = voice_read_text("/sys/module/" VOICE_PROFILE_MODULE_NAME "/initstate", value, sizeof(value));
	if (ret || strcmp(value, "live"))
		return ret ? ret : -ESTALE;
	snprintf(path, sizeof(path), "/proc/asound/card%u/id", card);
	ret = voice_read_text(path, value, sizeof(value));
	if (ret || strcmp(value, "RemoteSIMVoice"))
		return ret ? ret : -ESTALE;
	snprintf(path, sizeof(path), "/sys/class/sound/pcmC%uD0p/dev", card);
	ret = voice_read_text(path, value, sizeof(value));
	if (ret || sscanf(value, "%u:%u%c", &major_number, &minor_number, &extra) != 2 || major_number != 116)
		return ret ? ret : -ESTALE;
	*expected = makedev(major_number, minor_number);
	return 0;
}

/* PCM open itself acquires the backend. Hold the card's control descriptor
 * first: snd_ctl_open pins card->module without acquiring a voice stream.
 * Rechecking the nonce while pinned prevents unloading/reusing the card/minor
 * between the metadata checks and the hardware-acquiring PCM open.
 * Only CARD_INFO is used; no mixer/control changes are made.
 */
static int voice_pin_card(unsigned int card, const char *attempt, dev_t *expected)
{
	struct snd_ctl_card_info info;
	struct stat status;
	char path[160], value[96], extra;
	unsigned int major_number, minor_number;
	dev_t rechecked;
	int fd, ret = voice_target(card, attempt, expected);

	if (ret)
		return ret;
	snprintf(path, sizeof(path), "/sys/class/sound/controlC%u/dev", card);
	ret = voice_read_text(path, value, sizeof(value));
	if (ret || sscanf(value, "%u:%u%c", &major_number, &minor_number, &extra) != 2 || major_number != 116)
		return ret ? ret : -ESTALE;
	snprintf(path, sizeof(path), "/dev/snd/controlC%u", card);
	fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
	if (fd < 0)
		return -errno;
	ret = -ESTALE;
	if (fstat(fd, &status) || !S_ISCHR(status.st_mode) ||
	    status.st_rdev != makedev(major_number, minor_number))
		goto fail;
	memset(&info, 0, sizeof(info));
	if (ioctl(fd, SNDRV_CTL_IOCTL_CARD_INFO, &info) || info.card != (int)card ||
	    strncmp((char *)info.id, "RemoteSIMVoice", sizeof(info.id)) ||
	    strncmp((char *)info.driver, "RemoteSIMVoice", sizeof(info.driver)) ||
	    strncmp((char *)info.name, "Remote SIM Voice", sizeof(info.name)))
		goto fail;
	ret = voice_target(card, attempt, &rechecked);
	if (ret)
		goto fail;
	if (rechecked != *expected) {
		ret = -ESTALE;
		goto fail;
	}
	return fd;
fail:
	close(fd);
	return ret;
}

static void voice_signal(int number)
{
	stop_requested = number;
}

int main(int argc, char **argv)
{
	unsigned char *file = NULL;
	struct voice_wave wave;
	struct voice_stream stream = { .fd = STDIN_FILENO };
	struct voice_source stream_source = { .context = &stream, .read = voice_stream_read };
	struct voice_report report = {0};
	struct snd_pcm_info info;
	struct stat status;
	struct sigaction action = { .sa_handler = voice_signal };
	dev_t expected;
	char device[80], *end;
	unsigned long card;
	int input = -1, pcm = -1, control = -1, input_flags = -1, ret = -EINVAL;
	size_t copied = 0;
	bool execute, streaming, socket_mode;

	socket_mode = argc == 6 && !strcmp(argv[1], "--socket");
	if (!socket_mode && (argc != 5 || (strcmp(argv[1], "--check") && strcmp(argv[1], "--execute") && strcmp(argv[1], "--stream")))) {
		fprintf(stderr, "usage: voice_pcm_play --check|--execute CARD ATTEMPT_HEX WAV\n"
			"       voice_pcm_play --stream CARD ATTEMPT_HEX FRAMES (raw mono 16k S16 stdin, <=%us)\n"
			"       voice_pcm_play --socket CARD ATTEMPT_HEX FRAMES APP_UID (verified local socket, <=%us)\n",
			VOICE_PROFILE_STREAM_SECONDS, VOICE_PROFILE_STREAM_SECONDS);
		return 2;
	}
	execute = strcmp(argv[1], "--check") != 0;
	streaming = socket_mode || !strcmp(argv[1], "--stream");
	if (socket_mode)
		stream.fd = -1;
	errno = 0;
	card = strtoul(argv[2], &end, 10);
	if (errno || *end || !card || card > 31 || geteuid() != 0) {
		fprintf(stderr, "invalid card or root required\n");
		return 2;
	}
	if (streaming) {
		unsigned long frames;

		errno = 0;
		frames = strtoul(argv[4], &end, 10);
		if (errno || *end || !frames || frames > VOICE_STREAM_MAX_FRAMES || frames % VOICE_PERIOD)
			goto done;
		stream_source.frames = (unsigned int)frames;
		if (socket_mode) {
			stream.fd = voice_socket_connect(argv[3], argv[5]);
			if (stream.fd < 0) { ret = stream.fd; goto done; }
		}
		input_flags = fcntl(stream.fd, F_GETFL);
		if (input_flags < 0 || fcntl(stream.fd, F_SETFL, input_flags | O_NONBLOCK)) { ret = -errno; goto done; }
		goto ready;
	}
	input = open(argv[4], O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
	if (input < 0) { ret = -errno; goto done; }
	if (fstat(input, &status)) { ret = -errno; goto done; }
	if (!S_ISREG(status.st_mode) || status.st_size < 44 || status.st_size > VOICE_FILE_LIMIT)
		goto done;
	file = malloc((size_t)status.st_size);
	if (!file) { ret = -ENOMEM; goto done; }
	while (copied < (size_t)status.st_size) {
		ssize_t got = read(input, file + copied, (size_t)status.st_size - copied);

		if (got < 0 && errno == EINTR)
			continue;
		if (got <= 0) { ret = -EIO; goto done; }
		copied += (size_t)got;
	}
	ret = voice_parse_wave(file, copied, &wave);
	if (ret)
		goto done;
ready:
	if (!execute) {
		ret = voice_target((unsigned int)card, argv[3], &expected);
		goto done;
	}
	sigemptyset(&action.sa_mask);
	if (sigaction(SIGINT, &action, NULL) || sigaction(SIGTERM, &action, NULL) ||
	    sigaction(SIGHUP, &action, NULL) || sigaction(SIGALRM, &action, NULL)) {
		ret = -errno;
		goto done;
	}
	alarm(VOICE_LIMIT_MS / 1000);
	if (streaming) {
		const unsigned char *first;
		unsigned int frames;
		uint64_t now = voice_now();

		if (now == UINT64_MAX || now > UINT64_MAX - VOICE_LIMIT_MS) { ret = -EIO; goto done; }
		/* Require an actual first input period before opening any audio
		 * device. EOF during cancelled pipe startup cannot acquire hardware.
		 */
		ret = voice_stream_read(&stream, 0, &first, &frames, now + VOICE_LIMIT_MS);
		if (ret)
			goto done;
	}
	control = voice_pin_card((unsigned int)card, argv[3], &expected);
	if (control < 0) { ret = control; goto done; }
	snprintf(device, sizeof(device), "/dev/snd/pcmC%luD0p", card);
	pcm = open(device, O_RDWR | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
	if (pcm < 0) { ret = -errno; goto done; }
	if (fstat(pcm, &status) || !S_ISCHR(status.st_mode) || status.st_rdev != expected) { ret = -ESTALE; goto done; }
	memset(&info, 0, sizeof(info));
	if (ioctl(pcm, SNDRV_PCM_IOCTL_INFO, &info) || info.card != (int)card || info.device ||
	    info.stream != SNDRV_PCM_STREAM_PLAYBACK || strncmp((char *)info.id, "Remote SIM Voice", sizeof(info.id))) { ret = -ESTALE; goto done; }
	ret = streaming ? voice_play_source(pcm, &stream_source, &report) : voice_play_fd(pcm, &wave, &report);
done:
	if (pcm >= 0 && close(pcm) < 0 && !ret)
		ret = -errno;
	if (control >= 0 && close(control) < 0 && !ret)
		ret = -errno;
	alarm(0);
	if (input_flags >= 0 && fcntl(stream.fd, F_SETFL, input_flags) && !ret)
		ret = -errno;
	if (socket_mode && stream.fd >= 0 && close(stream.fd) < 0 && !ret)
		ret = -errno;
	if (input >= 0)
		close(input);
	free(file);
	printf("{\"error\":%d,\"executed\":%s,\"accepted_frames\":%u,\"drained\":%s,\"elapsed_ms\":%llu,\"cleanup_error\":%d}\n",
		ret, pcm >= 0 ? "true" : "false", report.accepted_frames, report.drained ? "true" : "false",
		(unsigned long long)report.elapsed_ms, report.cleanup_error);
	return ret ? 1 : 0;
}
#endif
