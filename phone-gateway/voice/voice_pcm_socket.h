/* Local transport only. No ALSA, DSP, phone, or system-policy operations. */
#ifndef VOICE_PCM_SOCKET_H
#define VOICE_PCM_SOCKET_H
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static int voice_socket_connect(const char *attempt, const char *uid_text)
{
	struct sockaddr_un address = { .sun_family = AF_UNIX };
	struct ucred peer;
	socklen_t length = sizeof(peer);
	unsigned long uid = 0;
	int fd, error = 0, ret;
	size_t i;

	if (strlen(attempt) != 32 || !*uid_text || strlen(uid_text) > 10)
		return -EINVAL;
	for (i = 0; i < 32; ++i)
		if (!((attempt[i] >= '0' && attempt[i] <= '9') || (attempt[i] >= 'a' && attempt[i] <= 'f')))
			return -EINVAL;
	for (i = 0; uid_text[i]; ++i) {
		if (uid_text[i] < '0' || uid_text[i] > '9')
			return -EINVAL;
		uid = uid * 10 + (unsigned int)(uid_text[i] - '0');
		if (uid > INT_MAX)
			return -EINVAL;
	}
	if (uid < 10000)
		return -EINVAL;
	snprintf(address.sun_path + 1, sizeof(address.sun_path) - 1, "original-sim-pcm-%s", attempt);
	fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
	if (fd < 0)
		return -errno;
	ret = connect(fd, (struct sockaddr *)&address,
		(socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1 + strlen(address.sun_path + 1)));
	if (ret < 0 && errno == EINPROGRESS) {
		struct pollfd wait = { .fd = fd, .events = POLLOUT };
		ret = poll(&wait, 1, 2000);
		if (ret <= 0) { ret = ret ? -errno : -ETIMEDOUT; goto fail; }
		length = sizeof(error);
		if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length)) { ret = -errno; goto fail; }
		if (length != sizeof(error) || error) { ret = error ? -error : -EIO; goto fail; }
	} else if (ret < 0) { ret = -errno; goto fail; }
	length = sizeof(peer);
	if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &length)) { ret = -errno; goto fail; }
	if (length != sizeof(peer) || peer.uid != uid) { ret = -EPERM; goto fail; }
	return fd;
fail:
	close(fd);
	return ret;
}
#endif
