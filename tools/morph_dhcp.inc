/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Recognize a DHCPv4 ACK at the inbound virtual NIC boundary. No copying,
 * logging or saving packet contents. This is passive evidence, not proof
 * that the guest installed an address or can reach an external service. */
static bool morph_dhcp_ack(const uint8_t *packet, size_t size,
                           const uint8_t *mac)
{
    const uint8_t *ip, *udp, *bootp, *option;
    size_t header, ip_len, udp_len, remaining;

    /* The lab is untagged IPv4. Ignore fragments and unsupported framing. */
    if (size < 14 + 20 || lduw_be_p(packet + 12) != 0x0800) {
        return false;
    }
    ip = packet + 14;
    header = (ip[0] & 0x0f) * 4;
    ip_len = lduw_be_p(ip + 2);
    if ((ip[0] >> 4) != 4 || header < 20 || ip[9] != 17 ||
        (lduw_be_p(ip + 6) & 0x3fff) || ip_len > size - 14 ||
        ip_len < header + 8) {
        return false;
    }
    udp = ip + header;
    udp_len = lduw_be_p(udp + 4);
    if (lduw_be_p(udp) != 67 || lduw_be_p(udp + 2) != 68 ||
        udp_len != ip_len - header || udp_len < 8 + 240) {
        return false;
    }
    bootp = udp + 8;
    if (bootp[0] != 2 || bootp[1] != 1 || bootp[2] != 6 ||
        memcmp(bootp + 28, mac, 6) != 0 ||
        ldl_be_p(bootp + 236) != 0x63825363) {
        return false;
    }
    option = bootp + 240;
    remaining = udp_len - 8 - 240;
    while (remaining) {
        uint8_t code = *option++;
        remaining--;
        if (code == 0) {
            continue;
        }
        if (code == 255 || !remaining) {
            return false;
        }
        uint8_t length = *option++;
        remaining--;
        if (length > remaining) {
            return false;
        }
        if (code == 53) {
            return length == 1 && option[0] == 5;
        }
        option += length;
        remaining -= length;
    }
    return false;
}
