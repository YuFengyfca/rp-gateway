"""Prepare a reversible two-device gateway route without changing SIM meaning.

The owner keeps the original phone and Xiaomi endpoint registered together.
The default remains the original phone; the authenticated phone page encodes a
device choice in the request URI (9901/9902), which the PBX validates and maps
to a fixed endpoint. An absent setting retains the original phone. Unknown
settings fail closed. Preparing these transforms does not activate a gateway.
"""


def extensions(text):
    start = text.index('[remote-in]\n')
    end = text.index('\n[', start + 1)
    section = text[start:end]
    anchors = [
        ' same => n,Dial(PJSIP/gsmgateway,60,b(gsm-header^s^1(${EXTEN}))U(gsm-test-tone^${DB(original-sim/test-attempt)}))\n',
        ' same => n,Dial(PJSIP/gsmgateway,60,b(gsm-header^s^1(${EXTEN}^${GSM_SIM}))U(gsm-test-tone^${DB(original-sim/test-attempt)}))\n',
        ' same => n,Dial(PJSIP/${GSM_DEVICE},60,b(gsm-header^s^1(${GSM_NUMBER}))U(gsm-test-tone^${DB(original-sim/test-attempt)}))\n',
        ' same => n,Dial(PJSIP/${GSM_DEVICE},60,b(gsm-header^s^1(${GSM_NUMBER}^${GSM_SIM}))U(gsm-test-tone^${DB(original-sim/test-attempt)}))\n',
    ]
    anchor = next((value for value in anchors if section.count(value) == 1), None)
    if anchor is None or 'VOICE_GATEWAY' in text:
        raise ValueError('Unknown or already migrated outgoing dialplan')
    selection = (
        ' same => n,Set(VOICE_GATEWAY=${DB(original-sim/gateway)})\n'
        ' same => n,ExecIf($["${VOICE_GATEWAY}" = ""]?Set(VOICE_GATEWAY=gsmgateway))\n'
        ' same => n,Set(OUTBOUND_NUMBER=${EXTEN})\n'
        ' same => n,ExecIf($["${EXTEN:0:4}" = "9901"]?Set(VOICE_GATEWAY=gsmgateway))\n'
        ' same => n,ExecIf($["${EXTEN:0:4}" = "9901"]?Set(OUTBOUND_NUMBER=${EXTEN:4}))\n'
        ' same => n,ExecIf($["${EXTEN:0:4}" = "9902"]?Set(VOICE_GATEWAY=xiaomi-gateway))\n'
        ' same => n,ExecIf($["${EXTEN:0:4}" = "9902"]?Set(OUTBOUND_NUMBER=${EXTEN:4}))\n'
        ' same => n,GotoIf($["${VOICE_GATEWAY}" != "gsmgateway" & '
        '"${VOICE_GATEWAY}" != "xiaomi-gateway"]?closed)\n'
    )
    validation_options = [
        (' same => n,GotoIf($[${REGEX("^([+]?[1-9][0-9]{6,14}|10010)$" ${EXTEN})} != 1]?invalid)\n'
         ' same => n,GotoIf($["${DB(original-sim/test-number)}" != "" & "${DB(original-sim/test-number)}" != "${EXTEN}"]?invalid)\n'),
        (' same => n,GotoIf($[${REGEX("^([+]?[1-9][0-9]{6,14}|10010)$" ${GSM_NUMBER})} != 1]?invalid)\n'
         ' same => n,GotoIf($["${DB(original-sim/test-number)}" != "" & "${DB(original-sim/test-number)}" != "${GSM_NUMBER}"]?invalid)\n'),
    ]
    validation = next((value for value in validation_options if section.count(value) == 1), None)
    if validation is None:
        raise ValueError('Unknown outbound validation block')
    section = section.replace(validation, selection +
                             ' same => n,GotoIf($[${REGEX("^([+]?[1-9][0-9]{6,14}|10010)$" ${OUTBOUND_NUMBER})} != 1]?invalid)\n'
                             ' same => n,GotoIf($["${DB(original-sim/test-number)}" != "" & "${DB(original-sim/test-number)}" != "${OUTBOUND_NUMBER}"]?invalid)\n', 1)
    suffix = '^${GSM_SIM}' if '^${GSM_SIM}' in anchor else ''
    section = section.replace(anchor, ' same => n,Dial(PJSIP/${VOICE_GATEWAY},60,b(gsm-header^s^1(${OUTBOUND_NUMBER}'+suffix+'))U(gsm-test-tone^${DB(original-sim/test-attempt)}))\n', 1)
    return text[:start] + section + text[end:]


def dashboard(text):
    anchor = "            cli = '/usr/sbin/asterisk'\n"
    if text.count(anchor) != 1 or 'database get original-sim gateway' in text:
        raise ValueError('Unknown or already migrated voice status method')
    selected = r'''            selected = subprocess.run([cli, '-rx', 'database get original-sim gateway'],
                                      capture_output=True, text=True, timeout=3, check=False).stdout.strip()
            if selected == 'Database entry not found.':
                gateway = 'gsmgateway'
            else:
                choice = re.fullmatch(r'Value:\s*(gsmgateway|xiaomi-gateway)', selected)
                if not choice:
                    return {'available': False, 'registered': False, 'live_gate': False}
                gateway = choice[1]
'''
    result = text.replace(anchor, anchor + selected, 1)
    old = "'pjsip show endpoint gsmgateway'"
    if result.count(old) != 1:
        raise ValueError('Unknown endpoint status command')
    result = result.replace(old, "'pjsip show endpoint ' + gateway", 1)
    old = "re.search(r'Endpoint:\\s+gsmgateway\\s+\\w+', endpoint)"
    if result.count(old) != 1:
        raise ValueError('Unknown endpoint identity check')
    result = result.replace(old, "re.search(r'Endpoint:\\s+' + re.escape(gateway) + r'\\s+\\w+', endpoint)", 1)
    old = "re.search(r'gsmgateway/.*\\s+(Avail|Reachable)\\b', contact)"
    if result.count(old) != 1:
        raise ValueError('Unknown contact identity check')
    return result.replace(old, "re.search(r'^\\s*Contact:\\s+' + re.escape(gateway) + r'/.*\\s+(Avail|Reachable)\\b', contact, re.M)", 1)


def incoming(text):
    old = "r'PJSIP/gsmgateway-[0-9a-f]{8}'"
    if text.count(old) != 1:
        raise ValueError('Unknown pending-call parent identity check')
    return text.replace(old, "r'PJSIP/(?:gsmgateway|xiaomi-gateway)-[0-9a-f]{8}'", 1)


def incoming_origin(text):
    """Pass this call's AGI-observed source to every new browser leg.

    The pre-dial handler runs on the callee's PJSIP channel; adding headers
    directly on gsm-in would only modify the phone's incoming channel.
    """
    if '[incoming-origin-header]' in text:
        raise ValueError('Incoming source already configured')
    start=text.index('[gsm-in]\n');end=text.index('\n[',start+1)
    section=text[start:end]
    for duration in ('REMOTE_READY_LEFT','REMOTE_RING_LEFT'):
        old=' same => n,Dial(${REMOTE_CONTACTS},${'+duration+'})\n'
        if section.count(old)!=1:raise ValueError('Unknown incoming browser route')
        section=section.replace(old,old[:-2]+',b(incoming-origin-header^s^1(${INCOMING_DEVICE}^${INCOMING_SIM})))\n',1)
    header='''
[incoming-origin-header]
exten => s,1,ExecIf($["${ARG1}" = "original" | "${ARG1}" = "xiaomi"]?Set(PJSIP_HEADER(add,X-GSM-Device)=${ARG1}))
 same => n,ExecIf($["${ARG2}" = "1" | "${ARG2}" = "2"]?Set(PJSIP_HEADER(add,X-GSM-SIM)=${ARG2}))
 same => n,Return()
'''
    return text[:start]+section+text[end:]+header
