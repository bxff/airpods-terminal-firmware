/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef USBPODS_PEER_RETURN_POLICY_H
#define USBPODS_PEER_RETURN_POLICY_H
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

/* Reachability is not playback intent. This records provenance only; route
 * permission remains in route_policy.h. No timeout releases a route hold. */
typedef struct {
    uint32_t epoch, request_epoch, request_ms, profile_generation;
    uint8_t quiet_peer[6], outbound_peer[6];
    uint16_t acl_handle, avdtp_cid, outbound_cid, outbound_acl_handle;
    bool quiet_active, request_valid, acl_valid, profile_valid, outbound_pending;
    bool outbound_acl_valid;
} usbpods_peer_return_t;

static inline void usbpods_peer_return_invalidate(usbpods_peer_return_t *p) {
    p->epoch++;
    p->request_valid=p->acl_valid=p->profile_valid=false;
}
static inline void usbpods_peer_return_cancel(usbpods_peer_return_t *p) {
    usbpods_peer_return_invalidate(p);
    p->quiet_active=p->outbound_pending=p->outbound_acl_valid=false;
}
static inline void usbpods_peer_return_begin(usbpods_peer_return_t *p,const uint8_t peer[6]) {
    usbpods_peer_return_invalidate(p);
    memcpy(p->quiet_peer,peer,6);
    p->quiet_active=true;
    /* Cancelling a retry timer does not cancel an outstanding controller page. */
}
static inline void usbpods_peer_return_outgoing(usbpods_peer_return_t *p,const uint8_t peer[6]) {
    usbpods_peer_return_invalidate(p);
    if (p->outbound_pending) return;
    memcpy(p->outbound_peer,peer,6);
    p->outbound_pending=true;
    p->outbound_acl_valid=false;
    p->outbound_cid=0;
}
static inline void usbpods_peer_return_outgoing_done(usbpods_peer_return_t *p,
                                                    const uint8_t peer[6],uint16_t cid) {
    if (p->outbound_pending && !memcmp(peer,p->outbound_peer,6) &&
        (!p->outbound_cid || p->outbound_cid==cid)) {
        p->outbound_pending=false;
        p->outbound_acl_valid=false;
    }
}
static inline void usbpods_peer_return_disconnected(usbpods_peer_return_t *p,uint16_t handle) {
    if (p->acl_valid && p->acl_handle==handle) usbpods_peer_return_invalidate(p);
    if (p->outbound_pending && p->outbound_acl_valid && p->outbound_acl_handle==handle) {
        p->outbound_pending=p->outbound_acl_valid=false;
    }
}
static inline void usbpods_peer_return_request(usbpods_peer_return_t *p,
                        const uint8_t peer[6],bool acl,uint32_t now,bool eligible) {
    if (!p->quiet_active || !acl || memcmp(peer,p->quiet_peer,6)) return;
    p->request_valid=p->acl_valid=p->profile_valid=false;
    if (!eligible || p->outbound_pending) return;
    p->request_valid=true;
    p->request_epoch=p->epoch;
    p->request_ms=now;
}
static inline void usbpods_peer_return_acl(usbpods_peer_return_t *p,
             const uint8_t peer[6],bool acl,uint8_t status,uint16_t handle,uint32_t now) {
    if (p->outbound_pending && acl && !status && !memcmp(peer,p->outbound_peer,6)) {
        p->outbound_acl_handle=handle;
        p->outbound_acl_valid=true;
    }
    if (!p->quiet_active || memcmp(peer,p->quiet_peer,6)) return;
    bool valid=acl && !status && p->request_valid && !p->outbound_pending &&
        p->request_epoch==p->epoch && (uint32_t)(now-p->request_ms)<=30000u;
    p->request_valid=false;
    p->acl_valid=valid;
    p->profile_valid=false;
    if (valid) p->acl_handle=handle;
}
static inline void usbpods_peer_return_profile(usbpods_peer_return_t *p,
            const uint8_t peer[6],uint16_t handle,uint16_t cid,uint32_t generation,
            uint32_t now,bool secure) {
    p->profile_valid=false;
    if (!p->quiet_active || !p->acl_valid || p->outbound_pending || !secure ||
        memcmp(peer,p->quiet_peer,6) || handle!=p->acl_handle ||
        p->request_epoch!=p->epoch || (uint32_t)(now-p->request_ms)>30000u) return;
    p->profile_valid=true;
    p->avdtp_cid=cid;
    p->profile_generation=generation;
}
static inline bool usbpods_peer_return_matches(const usbpods_peer_return_t *p,
              const uint8_t peer[6],uint16_t handle,uint16_t cid,uint32_t generation) {
    return p->quiet_active && p->profile_valid && p->request_epoch==p->epoch &&
        !p->outbound_pending && !memcmp(peer,p->quiet_peer,6) &&
        p->acl_handle==handle && p->avdtp_cid==cid && p->profile_generation==generation;
}
#endif
