import json
from dataclasses import dataclass


@dataclass(frozen=True)
class ItilPreset:
    id: str
    name: str
    description: str
    workflow_hint: str
    payload_template: dict


ITIL_PRESETS: dict[str, ItilPreset] = {
    "freshservice": ItilPreset(
        id="freshservice",
        name="Freshservice",
        description="Workflow Automator -> Trigger Webhook bei Asset-Rückgabe",
        workflow_hint="Im Freshservice Workflow Automator als 'Trigger Webhook' (POST, JSON) konfigurieren.",
        payload_template={
            "serial_number": "{{ticket.asset_serial_number}}",
            "ticket_ref": "FS-{{ticket.id}}",
            "triggered_by": "{{ticket.requester.email}}",
        },
    ),
    "servicenow": ItilPreset(
        id="servicenow",
        name="ServiceNow",
        description="Flow Designer -> REST Step (Outbound Integration)",
        workflow_hint="Im ServiceNow Flow Designer als 'REST' Action mit Header X-API-Key hinterlegen.",
        payload_template={
            "serial_number": "${trigger.asset.serial_number}",
            "ticket_ref": "${trigger.number}",
            "triggered_by": "${trigger.opened_by.email}",
        },
    ),
    "jira": ItilPreset(
        id="jira",
        name="Jira Service Management",
        description="Jira Automation -> Send Web Request",
        workflow_hint="In JSM Project Settings -> Automation -> 'Send web request' (POST, Custom Data) einfügen.",
        payload_template={
            "serial_number": "{{issue.Asset.SerialNumber}}",
            "ticket_ref": "{{issue.key}}",
            "triggered_by": "{{initiator.emailAddress}}",
        },
    ),
    "snipeit": ItilPreset(
        id="snipeit",
        name="Snipe-IT",
        description="Asset Status-Wechsel -> Webhook",
        workflow_hint="In Snipe-IT unter Settings -> Webhooks bei Status 'Pending Wipe' aktivieren.",
        payload_template={
            "serial_number": "{{asset.serial}}",
            "ticket_ref": "SNIPE-{{asset.asset_tag}}",
            "model": "{{asset.model.name}}",
        },
    ),
    "generic": ItilPreset(
        id="generic",
        name="Generischer REST-Webhook",
        description="Universelles JSON-Format für eigene Skripte / CMDBs",
        workflow_hint="Beliebiger HTTP-POST-Client mit Header X-API-Key und optionalem Idempotency-Key.",
        payload_template={
            "serial_number": "PF3X9K12",
            "ticket_ref": "RET-2026-001",
            "triggered_by": "it-helpdesk@example.com",
        },
    ),
}


def get_preset_json(provider: str) -> str:
    preset = ITIL_PRESETS.get(provider, ITIL_PRESETS["generic"])
    return json.dumps(preset.payload_template, indent=2, ensure_ascii=False)
