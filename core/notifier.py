"""
Notification Module - WhatsApp (CallMeBot) & Diagnostics.
Envoie des alertes immédiates en cas de créneau détecté et des rapports Heartbeat.
"""

import datetime

import requests

from core.config import WHATSAPP_PHONE, WHATSAPP_API_KEY


def send_whatsapp(message: str, max_retries: int = 4) -> bool:
    """
    Envoie un message WhatsApp via l'API CallMeBot avec retry et backoff exponentiel.
    Retourne True en cas de succès, False sinon.
    
    Args:
        message: Le message à envoyer.
        max_retries: Nombre maximum de retries en cas d'erreur temporaire (défaut: 4).
    """
    if not WHATSAPP_PHONE or not WHATSAPP_API_KEY:
        print("[!] WHATSAPP_PHONE ou WHATSAPP_API_KEY non configuré dans .env")
        return False

    for attempt in range(1, max_retries + 1):
        try:
            response = requests.get(
                "https://api.callmebot.com/whatsapp.php",
                params={"phone": WHATSAPP_PHONE, "text": message, "apikey": WHATSAPP_API_KEY},
                timeout=15,
                allow_redirects=False,
            )
            if response.status_code == 200:
                print("✅ CallMeBot a répondu HTTP 200 ; message envoyé avec succès.")
                return True
            if response.status_code == 403:
                print("❌ CallMeBot : HTTP 403 (accès refusé). Vérifiez la configuration ou le quota.")
                return False
            # Service unavailable is temporary → retry with backoff.
            if response.status_code == 503:
                if attempt < max_retries:
                    wait_time = min(2 ** attempt, 10)  # 2s, 4s, 8s, max 10s
                    print(f"⚠️ CallMeBot : HTTP {response.status_code} (tentative {attempt}/{max_retries}) → Retry dans {wait_time}s...")
                    import time
                    time.sleep(wait_time)
                    continue
                else:
                    print(f"❌ CallMeBot : HTTP {response.status_code} après {max_retries} tentatives. Vérifiez votre abonnement.")
                    return False
            else:
                print(f"⚠️ CallMeBot : réponse HTTP {response.status_code}, notification non confirmée.")
                return False
        except requests.Timeout:
            if attempt < max_retries:
                wait_time = min(2 ** attempt, 10)
                print(f"⏳ Délai CallMeBot dépassé (tentative {attempt}/{max_retries}) → Retry dans {wait_time}s...")
                import time
                time.sleep(wait_time)
                continue
            else:
                print("❌ Délai CallMeBot dépassé après plusieurs tentatives ; vérifiez votre connexion.")
                return False
        except requests.RequestException:
            if attempt < max_retries:
                wait_time = min(2 ** attempt, 10)
                print(f"⚠️ Erreur réseau CallMeBot (tentative {attempt}/{max_retries}) → Retry dans {wait_time}s...")
                import time
                time.sleep(wait_time)
                continue
            else:
                print("❌ Erreur réseau lors de l'envoi WhatsApp ; détails masqués pour protéger les identifiants.")
                return False
        except Exception:
            print("❌ Erreur inattendue lors de l'envoi WhatsApp ; détails masqués pour protéger les identifiants.")
            return False
    
    return False


def notify_slot_detected(center_name: str, slots_text: str, booking_url: str, alert_type: str = "🚨 CRÉNEAU DISPONIBLE") -> bool:
    """Alerte immédiate en cas d'ouverture de créneau ou d'anomalie détectée.
    
    Args:
        center_name: Nom du centre TLScontact.
        slots_text: Description des créneaux ou éléments détectés.
        booking_url: URL de réservation.
        alert_type: Type d'alerte (créneau confirmé ou vérification manuelle).
    """
    # Construire le message avec tous les détails
    lines = [
        f"{alert_type} TLScontact {center_name} !",
        "",
        f"📅 Éléments détectés :",
    ]
    
    # Ajouter chaque élément détecté sur une ligne séparée pour plus de clarté
    if "," in slots_text:
        for slot in slots_text.split(","):
            slot_clean = slot.strip()
            if slot_clean:
                lines.append(f"  • {slot_clean}")
    else:
        lines.append(f"  • {slots_text}")
    
    lines.extend([
        "",
        f"🔗 Lien direct : {booking_url}",
        "",
    ])
    
    # Message d'action différent selon le type d'alerte
    if "vérification" in alert_type.lower() or "manuelle" in alert_type.lower():
        lines.extend([
            "⚠️ Action requise : Connectez-vous immédiatement sur TLScontact",
            "pour vérifier manuellement si des créneaux sont disponibles.",
            "Le script a détecté un changement ou un élément suspect.",
        ])
    else:
        lines.append("⚡ Connectez-vous immédiatement pour finaliser la réservation !")
    
    alert_msg = "\n".join(lines)
    return send_whatsapp(alert_msg)


def notify_critical_error(title: str, error_details: str, current_url: str = "", action_required: str = "") -> bool:
    """Alerte immédiate WhatsApp en cas d'anomalie critique (dossier supprimé, blocage répété, etc.)."""
    lines = [
        f"🚨 [ALERTE CRITIQUE - TLScontact]",
        f"⚠️ {title}",
        "",
        f"🔍 Détails : {error_details}",
    ]
    if current_url:
        lines.append(f"🔗 Page : {current_url}")
    if action_required:
        lines.extend(["", f"👉 Action requise : {action_required}"])
    return send_whatsapp("\n".join(lines))


def notify_recovery(agent_name: str, previous_errors: int, details: str = "") -> bool:
    """Notifie le rétablissement du service après une série d'échecs."""
    msg = (
        f"✅ [RÉTABLISSEMENT - {agent_name}]\n"
        f"La surveillance du calendrier TLScontact est de nouveau opérationnelle après {previous_errors} échec(s) consécutif(s).\n"
    )
    if details:
        msg += f"ℹ️ {details}\n"
    return send_whatsapp(msg)


def send_heartbeat_report(
    agent_name: str,
    window_runs: int,
    success_count: int,
    error_count: int,
    start_time: datetime.datetime,
    next_run: datetime.datetime,
    last_error: str = "",
    consecutive_errors: int = 0,
    error_reasons: dict[str, int] | None = None,
) -> bool:
    """Envoie un rapport Heartbeat récapitulatif périodique détaillé.
    
    Args:
        error_reasons: Dictionnaire {type_erreur: comptage} pour le détail des échecs.
    """
    duration_hours = (datetime.datetime.now() - start_time).total_seconds() / 3600.0

    if success_count == 0 and error_count > 0:
        header_status = "🚨 Échec de toutes les vérifications sur la période"
        availability_line = "• Créneaux : INCONNUS (calendrier non atteint)"
    elif error_count > 0:
        header_status = f"⚠️ Surveillance partielle ({error_count} échec(s) sur {window_runs})"
        availability_line = f"• Créneaux : Aucun sur les {success_count} passage(s) réussi(s)"
    else:
        header_status = "✅ Surveillance 100% nominale"
        availability_line = "• Créneaux : Aucun ouvert (calendrier inspecté)"

    status = "100% Nominal" if error_count == 0 else f"{error_count} échec(s)"
    if consecutive_errors > 0:
        status += f" ({consecutive_errors} en cours)"

    lines = [
        f"🤖 [Résumé - {agent_name}]",
        header_status,
        "",
        f"📊 Bilan des {window_runs} vérifications (~{duration_hours:.1f}h) :",
        f"• Réussites : {success_count}/{window_runs}",
        f"• État : {status}",
        availability_line,
    ]

    # Détail des raisons d'échec si disponibles
    if error_reasons and error_reasons:
        reasons_summary = ", ".join(
            f"{reason}: {count}" for reason, count in sorted(error_reasons.items(), key=lambda x: -x[1])
        )
        lines.append(f"• Échecs : {reasons_summary}")
    elif error_count > 0:
        lines.append(f"• Échecs : {error_count} erreur(s)")
        if last_error:
            lines.append(f"• Dernière : {last_error[:150]}")

    lines.extend([
        "",
        f"🕒 Prochain résumé : {next_run.strftime('%H:%M')}",
        "Veille continue active.",
    ])

    print("\n📲 Envoi du résumé périodique WhatsApp...")
    return send_whatsapp("\n".join(lines))
