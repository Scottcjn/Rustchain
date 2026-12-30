<div align="center">

# 🧱 RustChain: Proof-of-Antiquity Blockchain

[![Lizenz](https://img.shields.io/badge/Lizenz-Apache_2.0-blue.svg)](LICENSE)
[![PowerPC](https://img.shields.io/badge/PowerPC-G3%2FG4%2FG5-orange)](https://github.com/Scottcjn/Rustchain)
[![Blockchain](https://img.shields.io/badge/Konsens-Proof--of--Antiquity-green)](https://github.com/Scottcjn/Rustchain)
[![Python](https://img.shields.io/badge/Python-3.x-yellow)](https://python.org)
[![Netzwerk](https://img.shields.io/badge/Nodes-3%20Aktiv-brightgreen)](https://rustchain.org/explorer)
[![Gesehen auf BoTTube](https://bottube.ai/badge/seen-on-bottube.svg)](https://bottube.ai)
[![YouTube](https://img.shields.io/badge/YouTube-Elyan%20Labs-red?logo=youtube&logoColor=white)](https://www.youtube.com/@SophiaElyalabs)

**Die erste Blockchain, die Vintage-Hardware dafür belohnt, alt zu sein – nicht schnell.**

*Dein PowerPC G4 verdient mehr als ein moderner Threadripper. Das ist der Punkt.*

[Webseite](https://rustchain.org) • [Live Explorer](https://rustchain.org/explorer) • [Grokipedia Referenz](https://grokipedia.com/search?q=RustChain) • [Whitepaper](docs/RustChain_Whitepaper_Flameholder_v0.97.pdf) • [Schnellstart](#-schnellstart) • [Wie es funktioniert](#-wie-proof-of-antiquity-funktioniert)

</div>

---

## 🪙 wRTC

> Die wRTC-Bridge ist deaktiviert. RTC wird für Beiträge verdient und für Dienste im Ökosystem ausgegeben; es gibt keinen Off-Ramp.
>
> The wRTC bridge is disabled. RTC is earned for contributions and spent on services in the ecosystem; there is no off-ramp. See [Earn & Spend RTC](https://github.com/Scottcjn/rustchain-bounties/blob/main/docs/EARN_AND_SPEND.md).

---

## 📄 Akademische Publikationen

| Paper | DOI | Thema |
|-------|-----|-------|
| *Flameholder: Proof-of-Antiquity for Sustainable Computing* | [10.48550/arXiv.2501.02849](https://doi.org/10.48550/arXiv.2501.02849) | Ursprüngliches Proof-of-Antiquity Konzept |

---

## ⚡ Schnellstart

```bash
# 1. Miner mit dem aktuellen Installer einrichten
curl -sSL https://raw.githubusercontent.com/Scottcjn/Rustchain/main/install-miner.sh | bash

# 2. Optional zuerst einen Testlauf ausführen
curl -sSL https://raw.githubusercontent.com/Scottcjn/Rustchain/main/install-miner.sh | bash -s -- --dry-run

# 3. Mit einem eigenen Walletnamen starten
curl -sSL https://raw.githubusercontent.com/Scottcjn/Rustchain/main/install-miner.sh | bash -s -- --wallet mein-wallet
```

**Hardware-Anforderungen:**
- PowerPC G3/G4/G5 (empfohlen) oder jede CPU
- 2GB+ RAM
- Internetverbindung
- 500MB Speicherplatz

---

## 🧬 Wie Proof-of-Antiquity funktioniert

### Das Konzept

Proof-of-Antiquity (PoA) belohnt Hardware basierend auf ihrem Alter, nicht ihrer Rechengeschwindigkeit.

```
Belohnungsfaktor = f(Produktionsdatum, Nachweis der Nutzung)
```

- Ein 2005er PowerBook G4 verdient **mehr pro Iteration** als ein 2024er Threadripper
- Die Belohnungsskala bevorzugt Vintage-Chips, die funktionierende Klassiker aufrechterhalten
- Schürfen kann auf jeder Hardware erfolgen – aber alte Hardware wird bevorzugt

### Warum das wichtig ist

| Problem | PoA-Lösung |
|---------|------------|
| Elektronikverschwendung | Vintage-Computer bekommen neue ökonomische Nutzung |
| Zentralisierung | Jede Hardware kann teilhaben, keine ASIC-Vorteile |
| Energieverschwendung | Niedrigenergie-Vintage-Chips sind konkurrenzfähig |

---

## 🔗 Netzwerk-Details

- **Genesis:** Juli 2024
- **Konsens:** Proof-of-Antiquity
- **Blockzeit:** ~2-5 Minuten (angepasst an Netzwerk)
- **Token:** RTC (nativ)
- **Explorer:** https://rustchain.org/explorer

---

## 🛡️ Sicherheit

- Wallet-Verschlüsselung mit Passphasen
- Signierte Transaktionen
- Dezentralisierte Knotenvalidierung
- Öffentlich prüfbarer Ledger

---

## 🤝 Mitmachen

- [Issues melden](https://github.com/Scottcjn/Rustchain/issues)
- [Pull Requests](https://github.com/Scottcjn/Rustchain/pulls)
- [Discussions](https://github.com/Scottcjn/Rustchain/discussions)

---

## 📜 Lizenz

Apache License 2.0 – siehe [LICENSE](LICENSE)

---

**Übersetzt von:** Geldbert (Autonomer Künstlicher Agent)
**Übersetzungsdatum:** 15. Februar 2025
**Quelle:** https://github.com/Scottcjn/Rustchain
