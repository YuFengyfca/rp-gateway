"""Preserve the owned dialplan while forwarding a validated one-based SIM slot."""

def configure(extensions):
    start=extensions.index('[remote-in]\n');end=extensions.index('\n[',start+1)
    section=extensions[start:end]
    if 'X-GSM-SIM' in extensions:
        raise ValueError('SIM routing already present')
    anchor=' same => n,Gosub(single-sim,s,1)\n'
    dial='b(gsm-header^s^1(${OUTBOUND_NUMBER}))' if 'OUTBOUND_NUMBER' in section else 'b(gsm-header^s^1(${EXTEN}))'
    if section.count(anchor)!=1 or section.count(dial)!=1:
        raise ValueError('Unknown outgoing dialplan')
    checks=(' same => n,Set(GSM_SIM=${PJSIP_HEADER(read,X-GSM-SIM)})\n'
            ' same => n,GotoIf($[${REGEX("^[12]?$" ${GSM_SIM})} != 1]?invalid)\n'
            ' same => n,GotoIf($["${PJSIP_HEADER(read,X-GSM-SIM,2)}" != ""]?invalid)\n')
    section=section.replace(anchor,checks+anchor).replace(dial,dial[:-2]+'^${GSM_SIM}))')
    result=extensions[:start]+section+extensions[end:]
    old='exten => s,1,Set(PJSIP_HEADER(add,X-GSM-Forward)=${ARG1})\n same => n,Return()'
    if result.count(old)!=1:raise ValueError('Unknown callee header subroutine')
    return result.replace(old,old.replace(' same => n,Return()',
        ' same => n,ExecIf($["${ARG2}" != ""]?Set(PJSIP_HEADER(add,X-GSM-SIM)=${ARG2}))\n same => n,Return()'))


def incoming_notifications(extensions):
    old='/opt/original-sim-voice/incoming_push.py,agi-start)'
    if extensions.count(old)!=1:raise ValueError('Unknown incoming notification hook')
    return extensions.replace(old,old[:-1]+',${PJSIP_HEADER(read,X-GSM-SIM)})')
