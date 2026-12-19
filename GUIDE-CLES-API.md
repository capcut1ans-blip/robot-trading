# Créer vos clés API (démo d'abord)

Règle d'or : **ne collez jamais vos clés dans le chat.** Vous les taperez vous-même sur le serveur du robot. Notez-les dans un endroit sûr : la clé secrète ne s'affiche qu'une seule fois.

Chaque plateforme vous donne 3 éléments : **API Key**, **Secret Key**, **Passphrase** (la passphrase, c'est vous qui la choisissez).

## 1. OKX — clé démo

1. Connectez-vous sur okx.com (ordinateur conseillé).
2. Menu **Trading** > **Demo Trading** (trading démo).
3. Cliquez sur l'icône de profil > **Demo Account API key** > **Create V5 API key for demo trading**.
4. Nom : `robot-demo`. Choisissez une passphrase et notez-la.
5. Permissions : cochez **Lecture (Read)** et **Trading (Trade)**. **Ne cochez PAS Retrait (Withdraw)** ni Transfert.
6. Adresse IP : laissez vide pour la démo (argent fictif), sauf si nous avons déjà loué le serveur : collez alors son IP.
7. Validez (code e-mail / SMS / Google Authenticator), puis notez API Key + Secret Key.

Bon à savoir : chez OKX, une clé avec droit de trading **sans IP** est supprimée après 14 jours sans utilisation. Avec une IP, elle n'expire pas. Jusqu'à 20 IP par clé.

## 2. Bitget — clé démo

1. Connectez-vous sur bitget.com.
2. Passez en **mode Démo** (bouton Démo / Demo Trading).
3. **Centre personnel** > **Gestion des API (API Key Management)** > **Créer une clé API démo**.
4. Nom : `robot-demo`. Choisissez une passphrase et notez-la.
5. Permissions : **Lecture** + **Trading (Spot)**. **Retrait désactivé.**
6. IP : même règle qu'OKX (vide en démo, IP du serveur ensuite).
7. Validez, puis notez API Key + Secret Key.

Bitget demande une vérification d'identité (KYC) pour le trading démo.

## 3. Avant l'argent réel (plus tard)

- Je vous donnerai l'IP fixe du serveur.
- Vous créerez de **nouvelles** clés sur le compte réel : Lecture + Trading, **sans retrait**, avec cette IP en liste blanche.
- Le robot ne passe en réel qu'avec votre accord écrit.

Sources : [OKX API FAQ](https://www.okx.com/en-us/help/api-faq), [Bitget démo API](https://www.bitget.com/docs/classic/demo-trading/rest-api)
