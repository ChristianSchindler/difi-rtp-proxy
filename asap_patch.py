#!/usr/bin/env python3
"""Apply the ASAP low-latency output patch to libRIST's src/rist-common.c.

Stock libRIST holds every received packet in the receiver queue until
packet_time + recovery_buffer (the `buffer=` URL parameter) has elapsed —
a fixed playout delay, so median latency ~= buffer even on a clean path.

This patch makes the output scheduler (receiver_output) release a packet
IMMEDIATELY when it is next in sequence (no hole in front of it in the
seq-indexed queue). Only packets behind a sequence gap keep waiting —
bounded by the recovery buffer, exactly as before — for the retransmission
to arrive. Result: worst-case latency unchanged (still the buffer window),
typical latency ~= path delay + output-thread jitter (<=5 ms).

Gated at runtime by the env var RIST_ASAP (unset/0 = stock behaviour), so
one binary serves as both the baseline and the low-latency variant.

Fails loudly (non-zero exit) if either anchor is missing or ambiguous, so
an upstream version bump cannot silently produce an unpatched build.
"""
import sys

# insertion point for the helper: the first forward declaration after the
# include block in rist-common.c (unique in v0.2.11 — the definition lacks ';')
HELPER_ANCHOR = ('static void rist_peer_recv(struct evsocket_ctx *evctx, '
                 'int fd, short revents, void *arg, bool *again);')

HELPER = '''#include <stdlib.h>

/* RIST_ASAP=1 enables low-latency ("as soon as possible") output: in-order
 * packets are released to the application immediately instead of being held
 * for the full recovery-buffer playout delay. Packets behind a sequence gap
 * still wait for retransmission (bounded by the recovery buffer), so
 * worst-case latency is unchanged while typical latency drops to path delay
 * plus output-thread jitter. */
static int rist_asap_enabled(void)
{
\tstatic int mode = -1;
\tif (mode == -1) {
\t\tconst char *e = getenv("RIST_ASAP");
\t\tmode = (e && e[0] != '\\0' && e[0] != '0') ? 1 : 0;
\t}
\treturn mode;
}

'''

# The playout wait in receiver_output(): head-of-queue packet is not due yet.
# `holes == 0` there means the packet is contiguous with the last one output
# (the receiver queue is seq-indexed), i.e. nothing is being waited for — in
# ASAP mode we skip the wait and deliver it now. The hole/gap wait earlier in
# the function is left untouched, preserving the retransmission window.
WAIT_OLD = ('else if (b->target_output_time > now && '
            '(!f->currently_scaling_buffer')
WAIT_NEW = ('else if (!(rist_asap_enabled() && holes == 0) && '
            'b->target_output_time > now && (!f->currently_scaling_buffer')

# In ASAP mode the reader sits right at the head of the queue, so a packet
# arriving at or behind last_seq_output (e.g. a spurious retransmission of a
# merely-reordered packet whose original already got delivered) would be
# inserted BEHIND the reader and flushed as a stale duplicate a full
# ring-wrap later. Stock mode never hits this: its reader lags a whole
# buffer window, so the copy lands in front of the reader and is deduped.
# Drop such packets at enqueue instead.
ENQUEUE_ANCHOR = '\t/* Now, we insert the packet into receiver queue */'

ENQUEUE_GUARD = '''\tif (rist_asap_enabled()) {
\t\tint32_t asap_behind = (int32_t)(seq - f->last_seq_output);
\t\tif (f->short_seq)
\t\t\tasap_behind = (int16_t)((uint16_t)seq - (uint16_t)f->last_seq_output);
\t\tif (asap_behind <= 0) {
\t\t\tpthread_mutex_lock(&(get_cctx(peer)->stats_lock));
\t\t\tf->stats_instant.dropped_late++;
\t\t\tpthread_mutex_unlock(&(get_cctx(peer)->stats_lock));
\t\t\treturn -1;
\t\t}
\t}

'''

# Belt-and-braces twin of the enqueue guard: the enqueue check reads
# last_seq_output unlocked while the output thread updates it, so a duplicate
# arriving in exactly that window can still land behind the reader. Catch it
# at delivery time instead of handing it to the application a ring-wrap later.
OUTPUT_ANCHOR = ('if (b->type == RIST_PAYLOAD_TYPE_DATA_RAW) {\n\n'
                 '\t\t\t\tnow = timestampNTP_u64();')

OUTPUT_GUARD = '''if (b->type == RIST_PAYLOAD_TYPE_DATA_RAW) {
\t\t\t\tif (rist_asap_enabled()) {
\t\t\t\t\tuint32_t asap_next = f->last_seq_output + 1;
\t\t\t\t\tif (f->short_seq)
\t\t\t\t\t\tasap_next = (uint16_t)asap_next;
\t\t\t\t\tint32_t asap_d = (int32_t)(b->seq - asap_next);
\t\t\t\t\tif (f->short_seq)
\t\t\t\t\t\tasap_d = (int16_t)(uint16_t)(b->seq - asap_next);
\t\t\t\t\tif (asap_d < 0)
\t\t\t\t\t\tgoto next; /* stale duplicate behind the reader — drop, keep last_seq_output */
\t\t\t\t}

\t\t\t\tnow = timestampNTP_u64();'''


# The NACK loop (receiver_nack_output) only treats a missing seq as recovered
# while the packet still sits in receiver_queue[idx]. In ASAP mode the output
# thread delivers a retransmission (and frees its slot) almost immediately, so
# the loop never sees it, keeps NACKing until max_retries and the sender
# resends every recovered packet ~max_retries times (all but the first copy
# end up as dropped_late). Treat any seq at or behind last_seq_output as done:
# it was either delivered or given up on by the output thread, and NACKing it
# again can only produce a stale duplicate.
NACK_ANCHOR = '\t\t} else if (f->receiver_queue[idx]) {'

NACK_GUARD = '''\t\t} else if (rist_asap_enabled() && (f->short_seq
\t\t\t\t? (int16_t)((uint16_t)mb->seq - (uint16_t)f->last_seq_output) <= 0
\t\t\t\t: (int32_t)(mb->seq - f->last_seq_output) <= 0)) {
\t\t\t/* ASAP: already delivered (or skipped) by the output thread */
\t\t\tremove_from_queue_reason = 11;
\t\t\tif (mb->nack_count > 0) {
\t\t\t\tpthread_mutex_lock(&ctx->common.stats_lock);
\t\t\t\tf->stats_instant.recovered++;
\t\t\t\tf->stats_instant.recovered_sum += mb->nack_count;
\t\t\t\tpthread_mutex_unlock(&ctx->common.stats_lock);
\t\t\t}
'''


def main() -> None:
    path = sys.argv[1]
    with open(path) as fh:
        src = fh.read()
    for anchor in (HELPER_ANCHOR, WAIT_OLD, ENQUEUE_ANCHOR, OUTPUT_ANCHOR,
                   NACK_ANCHOR):
        n = src.count(anchor)
        if n != 1:
            sys.exit(f'anchor found {n} times (expected 1): {anchor[:60]}...')
    src = src.replace(HELPER_ANCHOR, HELPER + HELPER_ANCHOR)
    src = src.replace(WAIT_OLD, WAIT_NEW)
    src = src.replace(ENQUEUE_ANCHOR, ENQUEUE_GUARD + ENQUEUE_ANCHOR)
    src = src.replace(OUTPUT_ANCHOR, OUTPUT_GUARD)
    src = src.replace(NACK_ANCHOR, NACK_GUARD + NACK_ANCHOR)
    with open(path, 'w') as fh:
        fh.write(src)
    print(f'ASAP patch applied to {path}')


if __name__ == '__main__':
    main()
