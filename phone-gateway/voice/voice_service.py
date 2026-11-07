#!/usr/bin/env python3
"""Root-only normal routing control. Does not dial, answer or terminate calls.

Diagnostic windows and normal service share the existing PBX entry gate;
an active diagnostic owner may never be replaced by normal activation.
The host deployer separately verifies the installed APK before attesting it.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import uuid
import re
from arm_call_test import cli, value

REVIEWED_BACKEND = '3177766d490a7f21da2deb8efe34653fc84e2f8b8105c7ef5c7bbd74a2fe7a77'


def outgoing_early_media_dialplan(extensions):
    """Prepare the browser's media after admission without answering the call.

    The gateway's final response still determines real call establishment.
    Keep incoming routing and the existing diagnostic Echo extension intact.
    """
    header = '[remote-in]\n'
    if extensions.count(header) != 1:
        raise RuntimeError('Expected one normal outgoing context')
    start = extensions.index(header)
    end = extensions.find('\n[', start + len(header))
    if end < 0:
        end = len(extensions)
    section = extensions[start:end]
    anchor = ' same => n,Gosub(single-sim,s,1)\n same => n,Dial(PJSIP/gsmgateway,60,'
    if section.count(anchor) != 1 or 'Progress()' in section:
        raise RuntimeError('Unknown outgoing routing or progress already configured')
    changed = section.replace(anchor, anchor.replace('\n same => n,Dial(',
        '\n same => n,Progress()\n same => n,Dial('), 1)
    return extensions[:start] + changed + extensions[end:]


def incoming_wait_dialplan(extensions):
    """Keep the cellular call ringing while its authenticated client connects.

    This affects only gsm-in. No Answer(), retry after a refusal, carrier
    forwarding, notification transport, or change to normal call duration.
    """
    if 'REMOTE_RING_LEFT' in extensions:raise RuntimeError('Incoming wait already configured')
    start=extensions.index('[gsm-in]\n');end=extensions.index('\n[',start+1)
    section=extensions[start:end]
    old=' same => n,Dial(PJSIP/remote,45)\n'
    if section.count(old)!=1:raise RuntimeError('Unknown incoming routing')
    replacement=''' same => n,Ringing()
 same => n,Set(REMOTE_RING_LEFT=45)
 same => n,While($["${PJSIP_DIAL_CONTACTS(remote)}" = "" & ${REMOTE_RING_LEFT} > 0])
 same => n,Wait(1)
 same => n,Set(REMOTE_RING_LEFT=$[${REMOTE_RING_LEFT} - 1])
 same => n,EndWhile()
 same => n,GotoIf($[${REMOTE_RING_LEFT} <= 0]?no-client)
 same => n,Dial(${PJSIP_DIAL_CONTACTS(remote)},${REMOTE_RING_LEFT})
 same => n,Goto(incoming-done)
 same => n(no-client),Hangup(18)
 same => n(incoming-done),NoOp(Incoming remote call completed)
'''
    return extensions[:start]+section.replace(old,replacement)+extensions[end:]


def incoming_push_dialplan(extensions):
    """Notify without answering, with a hangup handler that expires this call."""
    if '[original-sim-notify-end]' in extensions:raise RuntimeError('Incoming notifications already configured')
    start=extensions.index('[gsm-in]\n');end=extensions.index('\n[',start+1)
    section=extensions[start:end];anchor=' same => n,Ringing()\n'
    if section.count(anchor)!=1:raise RuntimeError('Unknown incoming ringing rule')
    hook=' same => n,Set(CHANNEL(hangup_handler_push)=original-sim-notify-end,s,1(${UNIQUEID}))\n same => n,AGI(/opt/original-sim-voice/push-venv/bin/python,/opt/original-sim-voice/incoming_push.py,agi-start,${PJSIP_HEADER(read,X-GSM-SIM)})\n'
    extensions=extensions[:start]+section.replace(anchor,anchor+hook)+extensions[end:]
    return extensions+'\n[original-sim-notify-end]\nexten => s,1,AGI(/opt/original-sim-voice/push-venv/bin/python,/opt/original-sim-voice/incoming_push.py,agi-end,${ARG1})\n same => n,Return()\n'


def incoming_reconnect_dialplan(extensions):
    """Wait for a changed contact only after a transport/congestion failure.

    Explicit refusal, no answer, cancellation and completed calls are terminal.
    Fixed /proc/uptime reads bound waiting independently of wall-clock changes.
    """
    start=extensions.index('[gsm-in]\n');end=extensions.index('\n[',start+1)
    section=extensions[start:end]
    first=section.index(' same => n,Set(REMOTE_RING_LEFT=45)\n')
    last=section.index(' same => n(incoming-done),NoOp(Incoming remote call completed)\n')
    last+=len(' same => n(incoming-done),NoOp(Incoming remote call completed)\n')
    replacement=''' same => n,Set(REMOTE_RING_STARTED=${SHELL(/usr/bin/cut -d. -f1 /proc/uptime)})
 same => n,Set(REMOTE_RING_LEFT=45)
 same => n,Set(REMOTE_RING_LAST=)
 same => n,While($[${REMOTE_RING_LEFT} > 0])
 same => n,Set(REMOTE_CONTACTS=${PJSIP_DIAL_CONTACTS(remote)})
 same => n,GotoIf($["${REMOTE_CONTACTS}" = "" | "${REMOTE_CONTACTS}" = "${REMOTE_RING_LAST}"]?next-contact)
 same => n,Set(REMOTE_RING_LAST=${REMOTE_CONTACTS})
 same => n,Dial(${REMOTE_CONTACTS},${REMOTE_RING_LEFT})
 same => n,GotoIf($["${DIALSTATUS}" != "CHANUNAVAIL" & "${DIALSTATUS}" != "CONGESTION"]?incoming-done)
 same => n(next-contact),Wait(1)
 same => n,Set(REMOTE_RING_LEFT=$[45 - (${SHELL(/usr/bin/cut -d. -f1 /proc/uptime)} - ${REMOTE_RING_STARTED})])
 same => n,EndWhile()
 same => n(no-client),Hangup(18)
 same => n(incoming-done),NoOp(Incoming remote call completed)
'''
    section=section[:first]+replacement+section[last:]
    return extensions[:start]+section+extensions[end:]


def incoming_ready_dialplan(extensions):
    """Modern clients acknowledge a pending call AFTER their SIP registration.

    Only then target that exact contact. Older clients retain the old routing
    until a modern authenticated client has enabled readiness on this server.
    """
    if 'REMOTE_READY_MODE' in extensions:raise RuntimeError('Readiness already configured')
    start=extensions.index('[gsm-in]\n');end=extensions.index('\n[',start+1)
    section=extensions[start:end]
    anchor=' same => n,Set(REMOTE_RING_STARTED='
    if section.count(anchor)!=1:raise RuntimeError('Unknown reconnect routing')
    hook=''' same => n,Set(REMOTE_READY_MODE=legacy)
 same => n,AGI(/opt/original-sim-voice/push-venv/bin/python,/opt/original-sim-voice/incoming_push.py,agi-await,${UNIQUEID})
 same => n,GotoIf($["${REMOTE_READY_MODE}" = "expired"]?no-client)
 same => n,GotoIf($["${REMOTE_READY_MODE}" != "ready"]?legacy-ring)
 same => n,Set(REMOTE_CONTACTS=${PJSIP_DIAL_CONTACTS(remote)})
 same => n,GotoIf($[${REGEX("sip:${REMOTE_READY_CONTACT}@" ${REMOTE_CONTACTS})} = 0]?no-client)
 same => n,Dial(${REMOTE_CONTACTS},${REMOTE_READY_LEFT})
 same => n,Goto(incoming-done)
'''
    section=section.replace(anchor,hook+' same => n(legacy-ring),Set(REMOTE_RING_STARTED=')
    return extensions[:start]+section+extensions[end:]


def incoming_recovery_dialplan(extensions):
    """Retry a lost browser leg without extending the original ringing life.

    BUSY/ANSWER keep their normal end semantics. The AGI readiness store bounds
    retries to the original call expiry and checks the newly registered contact.
    """
    if 'incoming-ready-retry' in extensions:
        raise RuntimeError('Incoming recovery already configured')
    start=extensions.index('[gsm-in]\n');end=extensions.index('\n[',start+1)
    section=extensions[start:end]
    old=' same => n,Set(REMOTE_READY_MODE=legacy)\n'
    dial=' same => n,Dial(${REMOTE_CONTACTS},${REMOTE_READY_LEFT})\n same => n,Goto(incoming-done)\n'
    if section.count(old)!=1 or section.count(dial)!=1:
        raise RuntimeError('Unknown incoming readiness route')
    section=section.replace(old,' same => n,Set(REMOTE_TRIED_CONTACT=)\n same => n(incoming-ready-retry),Set(REMOTE_READY_MODE=legacy)\n')
    section=section.replace(dial,' same => n,GotoIf($["${REMOTE_READY_CONTACT}" = "${REMOTE_TRIED_CONTACT}"]?incoming-retry-pause)\n'
        ' same => n,Set(REMOTE_TRIED_CONTACT=${REMOTE_READY_CONTACT})\n'
        ' same => n,Dial(${REMOTE_CONTACTS},${REMOTE_READY_LEFT})\n'
        ' same => n,GotoIf($["${DIALSTATUS}" = "CHANUNAVAIL" | "${DIALSTATUS}" = "CONGESTION"]?incoming-ready-retry)\n'
        ' same => n,GotoIf($["${DIALSTATUS}" = "NOANSWER" & "${PJSIP_DIAL_CONTACTS(remote)}" != "${REMOTE_CONTACTS}"]?incoming-ready-retry)\n'
        ' same => n,Goto(incoming-done)\n'
        ' same => n(incoming-retry-pause),Wait(1)\n same => n,Goto(incoming-ready-retry)\n')
    return extensions[:start]+section+extensions[end:]


def incoming_parallel_clients_dialplan(extensions):
    """Independent ready/recovery legs; first answer wins without auto-answer.

    Keep admission and original-channel notification ownership on gsm-in.
    /n preserves each Local leg's retry state until its actual call ends.
    """
    if '[original-sim-client]' in extensions:raise RuntimeError('Parallel clients already configured')
    start=extensions.index('[gsm-in]\n');end=extensions.index('\n[',start+1)
    section=extensions[start:end]
    first=section.index(' same => n,Set(REMOTE_TRIED_CONTACT=)\n')
    closed=section.index(' same => n(closed),Hangup(21)\n',first)
    original=section[first:closed]
    branch=original
    if branch.count('agi-await,${UNIQUEID})')!=1 or branch.count('incoming-ready-retry')!=4 or \
       'b(incoming-origin-header^s^1(${INCOMING_DEVICE}^${INCOMING_SIM}))' not in branch or \
       not branch.endswith(' same => n,Hangup()\n'):
        raise RuntimeError('Unknown incoming recovery/origin route')
    branch=branch.replace(' same => n,Set(REMOTE_TRIED_CONTACT=)', 'exten => client,1,Set(REMOTE_TRIED_CONTACT=)',1)
    branch=branch.replace('Set(REMOTE_READY_MODE=legacy)', 'Set(REMOTE_READY_MODE=expired)')
    branch=branch.replace('agi-await,${UNIQUEID})','agi-await,${REMOTE_PARENT},--client,${REMOTE_CLIENT})')
    branch=branch.replace('PJSIP_DIAL_CONTACTS(remote)','PJSIP_DIAL_CONTACTS(${REMOTE_ENDPOINT})')
    fork=''' same => n,GotoIf($["${PJSIP_DIAL_CONTACTS(remote-native)}" = ""]?incoming-web-only)
 same => n,Set(__REMOTE_PARENT=${UNIQUEID})
 same => n,Set(__INCOMING_DEVICE=${INCOMING_DEVICE})
 same => n,Set(__INCOMING_SIM=${INCOMING_SIM})
 same => n,Dial(Local/web@original-sim-client/n&Local/native@original-sim-client/n,45)
 same => n,Hangup()
'''
    # With no registered native client, preserve the established web-only
    # path, including immediate decline. Native background wake will need its
    # own presence/PushKit contract, not a permanently waiting empty leg.
    web_only=original.replace(' same => n,Set(REMOTE_TRIED_CONTACT=)',
                              ' same => n(incoming-web-only),Set(REMOTE_TRIED_CONTACT=)',1)
    section=section[:first]+fork+web_only+section[closed:]
    entry='''
[original-sim-client]
exten => web,1,Set(REMOTE_CLIENT=web)
 same => n,Set(REMOTE_ENDPOINT=remote)
 same => n,Goto(client,1)
exten => native,1,Set(REMOTE_CLIENT=native)
 same => n,Set(REMOTE_ENDPOINT=remote-native)
 same => n,Goto(client,1)
'''
    return extensions[:start]+section+extensions[end:]+entry+branch


def incoming_call_identity_dialplan(extensions):
    """Bind native SIP offers to the server UUID, including recreated legs."""
    if 'X-Original-Call-ID' in extensions:raise RuntimeError('Incoming identity already configured')
    marker='\n[original-sim-client]\n'
    if extensions.count(marker)!=1:raise RuntimeError('Parallel incoming clients required')
    start=extensions.index(marker);end=extensions.find('\n[',start+len(marker))
    if end<0:end=len(extensions)
    branch=extensions[start:end]
    old='b(incoming-origin-header^s^1(${INCOMING_DEVICE}^${INCOMING_SIM}))'
    if branch.count(old)!=2 or branch.count('Set(REMOTE_READY_MODE=expired)')!=1:
        raise RuntimeError('Unknown native readiness branch')
    branch=branch.replace(old,'b(incoming-origin-header^s^1(${INCOMING_DEVICE}^${INCOMING_SIM}^${REMOTE_READY_CALL_ID}))')
    branch=branch.replace('Set(REMOTE_READY_MODE=expired)\n','Set(REMOTE_READY_MODE=expired)\n same => n,Set(REMOTE_READY_CALL_ID=)\n')
    result=extensions[:start]+branch+extensions[end:]
    marker='\n[incoming-origin-header]\n';start=result.index(marker);end=result.find('\n[',start+len(marker))
    if end<0:end=len(result)
    header=result[start:end]
    if header.count(' same => n,Return()')!=1:raise RuntimeError('Unknown incoming source header')
    identity=' same => n,ExecIf($[${REGEX("^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$" ${ARG3})} = 1]?Set(PJSIP_HEADER(add,X-Original-Call-ID)=${ARG3}))\n'
    header=header.replace(' same => n,Return()',identity+' same => n,Return()')
    return result[:start]+header+result[end:]


def separate_message_routing(extensions, endpoints):
    """Migrate the known voice configuration without rewriting SIP secrets.

    Asterisk's persistent Message/ast_msg_queue is not a voice channel. Its
    old sim-category membership must not hold normal calls permanently busy.
    """
    if '[message-in]' in extensions or 'message_context=' in endpoints:
        raise RuntimeError('Message routing already configured; inspect instead of overwriting')
    old='exten => s,1,Set(HELD=${LOCK(original-sim)})'
    if extensions.count(old)!=1 or extensions.count('GROUP_COUNT(original-sim@sim)')!=1 or \
       extensions.count('Set(GROUP(sim)=original-sim)')!=1:
        raise RuntimeError('Unknown single-SIM routing')
    extensions=extensions.replace(old,'exten => s,1,GotoIf($["${CHANNEL(channeltype)}" != "PJSIP"]?invalid)\n same => n,Set(HELD=${LOCK(original-sim)})')
    extensions=extensions.replace('GROUP_COUNT(original-sim@sim)','GROUP_COUNT(original-sim@voice)').replace(
        'Set(GROUP(sim)=original-sim)','Set(GROUP(voice)=original-sim)')
    boundary=' same => n,Hangup(17)\n'
    if extensions.count(boundary)!=1:raise RuntimeError('Unknown busy branch')
    extensions=extensions.replace(boundary,boundary+' same => n(invalid),Hangup(21)\n')
    extensions+='\n; Out-of-dialog messages never enter cellular call routing.\n[message-in]\nexten => _!,1,Set(GROUP(sim)=)\n same => n,Set(GROUP(voice)=)\n same => n,Hangup()\n'
    count=0
    def endpoint(match):
        nonlocal count
        section=match[0]
        if '\ntype=endpoint\n' not in section:return section
        contexts=re.findall(r'^context=(gsm-in|remote-in)$',section,re.M)
        if len(contexts)!=1:return section
        count+=1
        return section.replace('context='+contexts[0]+'\n','context='+contexts[0]+'\nmessage_context=message-in\n')
    endpoints=re.sub(r'^\[[^\]\n]+\]\n[^\[]*',endpoint,endpoints,flags=re.M)
    if count!=2:raise RuntimeError('Expected exactly two known SIP endpoints')
    return extensions,endpoints


def status():
    gate = value('live')
    if gate not in ('0', '1'):raise RuntimeError('Unknown routing state')
    test = value('test-attempt')
    return {'enabled':gate == '1' and not test, 'diagnosticActive':bool(test),
            'owner':value('service-owner') or None,
            'backendAttestedSha256':value('service-backend') or None,
            'channels':cli('core show channels count').splitlines()[:2]}


def change(action, owner, backend=None, folder=Path('/opt/original-sim-voice/test-authorizations')):
    parsed=uuid.UUID(owner)
    if str(parsed)!=owner or parsed.version!=4:raise ValueError('Canonical deployment UUID4 required')
    if action not in ('enable','disable'):raise ValueError('Unknown service operation')
    folder.mkdir(mode=0o700,exist_ok=True)
    with (folder/'.arm.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        before=status()
        if before['diagnosticActive']:raise RuntimeError('A diagnostic window owns the gate')
        if before['owner'] not in (None,owner):raise RuntimeError('Another deployment owns normal service')
        if action=='enable':
            if backend!=REVIEWED_BACKEND:raise RuntimeError('Installed backend attestation differs')
            if before['enabled'] and before['owner']==owner:return before
            if before['enabled']:raise RuntimeError('Unowned routing is already open')
            if before['channels']!=['0 active channels','0 active calls']:
                raise RuntimeError('PBX not idle; no activation')
            # The host checks phone health before entering this routing-only
            # transaction. Reachability here is not a claim of working audio.
            contacts=cli('pjsip show contacts')
            if sum('gsmgateway/' in line and ' Avail ' in line for line in contacts.splitlines())!=1:
                raise RuntimeError('Gateway is not uniquely reachable')
            cli('database put original-sim service-owner '+owner)
            cli('database put original-sim service-backend '+backend)
            cli('database put original-sim live 1')
        else:
            if before['owner']!=owner:raise RuntimeError('Cannot disable a foreign or unowned service')
            # Existing calls have already passed the dialplan entry gate.
            # Close admission only; never issue a channel hangup command.
            cli('database put original-sim live 0')
            cli('database del original-sim service-backend')
            cli('database del original-sim service-owner')
        after=status()
        if after['enabled']!=(action=='enable') or after['diagnosticActive']:
            raise RuntimeError('Routing readback differs; inspect before retrying')
        return after


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('status','enable','disable'),nargs='?',default='status')
    parser.add_argument('--owner');parser.add_argument('--backend-sha256')
    args=parser.parse_args()
    if os.geteuid()!=0:raise PermissionError('Dedicated PBX root required')
    if args.action!='status' and not args.owner:parser.error('Deployment owner required')
    print(json.dumps(status() if args.action=='status' else change(args.action,args.owner,args.backend_sha256)))


if __name__=='__main__':main()
