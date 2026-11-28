/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef USBPODS_ROUTE_POLICY_H
#define USBPODS_ROUTE_POLICY_H
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>
/* A pause belongs to the peer. A yield belongs to another host and persists
 * across teardown, silence, USB alt changes and incoming source baselines.
 * Only a deliberate local Connect releases a yield. */
typedef struct {
    bool peer_paused, yielded;
    bool peer_quiet;
    uint8_t peer_quiet_reason;
    bool explicit_pending, foreign_seen;
} usbpods_route_policy_t;
static inline bool usbpods_route_media_allowed(const usbpods_route_policy_t *p) {
    return !p->peer_paused && !p->yielded && !p->peer_quiet;
}
static inline bool usbpods_route_tx_allowed(bool media_allowed, bool mic_start,
                                           bool ownership_claim, bool automatic_release) {
    return media_allowed ? !automatic_release : !(mic_start || ownership_claim);
}
/* A fresh OWN=1 supersedes our prior release transaction. Its following
 * OWN=0 is a new peer relinquish, not the old acknowledgement. */
static inline bool usbpods_route_release_ack(bool *pending, uint8_t ownership) {
    if (ownership==1) { *pending=false; return false; }
    if (ownership==0 && *pending) { *pending=false; return true; }
    return false;
}
static inline void usbpods_route_cancel_return(usbpods_route_policy_t *p) {
    p->explicit_pending=false; p->foreign_seen=false;
}
static inline void usbpods_route_pause(usbpods_route_policy_t *p) {
    p->peer_paused=true; usbpods_route_cancel_return(p);
}
static inline void usbpods_route_yield(usbpods_route_policy_t *p) {
    p->yielded=true; usbpods_route_cancel_return(p);
}
static inline bool usbpods_route_peer_start(usbpods_route_policy_t *p) {
    if (p->yielded || p->peer_quiet) return false;
    p->peer_paused=false; return true;
}
static inline void usbpods_route_explicit_connect(usbpods_route_policy_t *p) {
    p->peer_paused=false; p->yielded=false;
    p->peer_quiet=false; p->peer_quiet_reason=0;
    usbpods_route_cancel_return(p);
}
static inline void usbpods_route_begin_return(usbpods_route_policy_t *p) {
    usbpods_route_explicit_connect(p);
    p->explicit_pending=true;
}
static inline void usbpods_route_confirm_local(usbpods_route_policy_t *p) {
    /* A local baseline does not release an existing yield. */
    usbpods_route_cancel_return(p);
}
static inline bool usbpods_route_foreign_active(usbpods_route_policy_t *p) {
    if (p->explicit_pending) { p->foreign_seen=true; return false; }
    return true;
}
static inline bool usbpods_route_return_expired(usbpods_route_policy_t *p) {
    bool yield=p->explicit_pending && p->foreign_seen;
    usbpods_route_cancel_return(p);
    return yield;
}
/* LibrePods' SMART_ROUTING_RESP is an OPACK payload. Unknown opcode-0x11
 * messages are not ownership release requests. No C-string assumptions. */
static inline bool usbpods_route_release_request(const uint8_t *packet, size_t size) {
    static const char key[]="SetOwnershipToFalse";
    if (size<6 || memcmp(packet,"\x04\x00\x04\x00\x11\x00",6)) return false;
    for (size_t i=6;i+sizeof(key)-1<=size;i++)
        if (!memcmp(packet+i,key,sizeof(key)-1)) return true;
    return false;
}
#endif
