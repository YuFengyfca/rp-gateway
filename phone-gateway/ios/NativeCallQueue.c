#include "NativeCallQueue.h"
#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

#define CAPACITY 64
struct pending {
    struct oc_call_command command;
    oc_call_result_h handler;
    void *arg;
};
struct oc_call_queue {
    pthread_mutex_t lock;
    struct mqueue *mq;
    struct oc_call_control *control;
    struct tmr finish_timer;
    struct pending pending[CAPACITY];
    unsigned head, count;
    bool closing, wake_pending;
    oc_call_event_h event;
    oc_call_closed_h closed;
    void *arg;
};

static void wake(int id, void *data, void *arg);
static void continue_queue(void *arg) { wake(0, NULL, arg); }

static void finish_close(void *arg)
{
    struct oc_call_queue *q = arg;
    int err = oc_call_control_detach(q->control);
    if (err) {
        /* Never close the host library while ownership remains uncertain. */
        tmr_start(&q->finish_timer, 10, finish_close, q);
        return;
    }
    q->control = NULL;
    q->mq = mem_deref(q->mq);
    if (q->closed) q->closed(q->arg);
    pthread_mutex_destroy(&q->lock);
    free(q);
}

static void call_event(const struct oc_call_snapshot *state, void *arg)
{
    struct oc_call_queue *q = arg;
    if (q->event) q->event(state, q->arg);
}

static void execute(struct oc_call_queue *q, struct pending *pending, bool cancel)
{
    const struct oc_call_command *cmd = &pending->command;
    struct oc_call_snapshot state = {0};
    uint64_t token = 0;
    int err = ECANCELED;
    if (!cancel) switch (cmd->operation) {
    case OC_DIAL: err = oc_call_control_dial_sim(q->control, cmd->uri, cmd->sim_slot, &token); break;
    case OC_ANSWER: err = oc_call_control_answer(q->control, cmd->token); break;
    case OC_HANGUP: err = oc_call_control_hangup(q->control, cmd->token); break;
    case OC_MUTE: err = oc_call_control_mute(q->control, cmd->token, cmd->muted); break;
    case OC_DIGIT: err = oc_call_control_digit(q->control, cmd->token, cmd->digit); break;
    case OC_SNAPSHOT: err = 0; break;
    }
    (void)oc_call_control_snapshot(q->control, &state);
    pending->handler(err, &state, pending->arg);
    memset(pending, 0, sizeof(*pending));
}

static void wake(int id, void *data, void *arg)
{
    struct oc_call_queue *q = arg;
    struct pending pending;
    bool cancel;
    (void)id; (void)data;
    tmr_cancel(&q->finish_timer);
    pthread_mutex_lock(&q->lock);
    q->wake_pending = false;
    pthread_mutex_unlock(&q->lock);
    /* Bound one batch so producer traffic cannot monopolize the SIP loop. */
    for (unsigned processed = 0; processed < 16; processed++) {
        pthread_mutex_lock(&q->lock);
        cancel = q->closing;
        if (!q->count) {
            pthread_mutex_unlock(&q->lock);
            break;
        }
        pending = q->pending[q->head];
        memset(&q->pending[q->head], 0, sizeof(pending));
        q->head = (q->head + 1) % CAPACITY; q->count--;
        pthread_mutex_unlock(&q->lock);
        execute(q, &pending, cancel);
    }
    pthread_mutex_lock(&q->lock);
    bool pending_more = q->count != 0;
    bool closing = q->closing;
    pthread_mutex_unlock(&q->lock);
    if (pending_more) {
        /* A nonzero delay yields even when timers enqueue more commands. */
        tmr_start(&q->finish_timer, 1, continue_queue, q);
        return;
    }
    if (closing) {
        struct oc_call_snapshot state;
        if (!oc_call_control_snapshot(q->control, &state) && state.token &&
            state.phase != OC_ENDED && state.phase != OC_IDLE)
            (void)oc_call_control_hangup(q->control, state.token);
        tmr_start(&q->finish_timer, 0, finish_close, q);
    }
}

int oc_call_queue_create(struct oc_call_queue **out, struct ua *ua,
                         oc_call_event_h event, oc_call_closed_h closed, void *arg)
{
    struct oc_call_queue *q;
    int err;
    if (!out || !ua || !closed) return EINVAL;
    *out = NULL;
    q = calloc(1, sizeof(*q));
    if (!q) return ENOMEM;
    err = pthread_mutex_init(&q->lock, NULL);
    if (err) { free(q); return err; }
    tmr_init(&q->finish_timer);
    q->event = event; q->closed = closed; q->arg = arg;
    err = mqueue_alloc(&q->mq, wake, q);
    if (!err) err = oc_call_control_attach(&q->control, ua, call_event, q);
    if (err) {
        mem_deref(q->mq); pthread_mutex_destroy(&q->lock); free(q); return err;
    }
    *out = q;
    return 0;
}

int oc_call_queue_submit(struct oc_call_queue *q, const struct oc_call_command *cmd,
                         oc_call_result_h handler, void *arg)
{
    int err = 0;
    unsigned index;
    if (!q || !cmd || !handler || cmd->operation < OC_DIAL || cmd->operation > OC_SNAPSHOT ||
        (cmd->operation == OC_DIAL && !memchr(cmd->uri, 0, sizeof(cmd->uri)))) return EINVAL;
    pthread_mutex_lock(&q->lock);
    if (q->closing) { err = ECANCELED; goto out; }
    if (q->count == CAPACITY) { err = EAGAIN; goto out; }
    index = (q->head + q->count) % CAPACITY;
    q->pending[index] = (struct pending){.command = *cmd, .handler = handler, .arg = arg};
    q->count++;
    if (!q->wake_pending) {
        err = mqueue_push(q->mq, 0, NULL);
        if (err) { q->count--; memset(&q->pending[index], 0, sizeof(q->pending[index])); }
        else q->wake_pending = true;
    }
out:
    pthread_mutex_unlock(&q->lock);
    return err;
}

int oc_call_queue_close(struct oc_call_queue *q)
{
    int err = 0;
    if (!q) return EINVAL;
    pthread_mutex_lock(&q->lock);
    if (!q->closing) {
        q->closing = true;
        if (!q->wake_pending) {
            err = mqueue_push(q->mq, 0, NULL);
            if (err) q->closing = false;
            else q->wake_pending = true;
        }
    }
    pthread_mutex_unlock(&q->lock);
    return err;
}
