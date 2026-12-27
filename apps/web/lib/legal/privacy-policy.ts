import type { LegalInfo } from "@/lib/api-types";
import type { Lang } from "@/lib/legal/load";

/**
 * The privacy policy (Art. 13 GDPR). It describes what the code does, so a change to what
 * MATE stores, sends or deletes belongs here in the same commit. Periods and optional parts
 * come from the server's settings. The wording needs the operator's legal review.
 */

export interface PolicySection {
  title: string;
  /** A string is a paragraph, an array a list. */
  body: (string | string[])[];
}

export function privacyPolicy(info: LegalInfo, lang: Lang): PolicySection[] {
  const t = (de: string, en: string) => (lang === "de" ? de : en);
  const days = (n: number) => t(`${n} Tage`, `${n} days`);

  const sections: PolicySection[] = [
    {
      title: t("Kurz gesagt", "In short"),
      body: [
        [
          t(
            "Deine Daten liegen auf dem Server, auf dem dieses MATE läuft. Jedes Konto hat einen eigenen, getrennten Bereich.",
            "Your data is on the server this MATE runs on. Every account has its own, separate area.",
          ),
          t(
            "MATE zeichnet auf, wie es benutzt wird, aber erst, wenn du beim ersten Anmelden zugestimmt hast. Du kannst das jederzeit unter Settings → Privacy abschalten.",
            "MATE records how it is used, but only after you agreed when you first signed in. You can switch it off at any time under Settings → Privacy.",
          ),
          t(
            "Was du eintippst, Chatnachrichten und Inhalte deiner Prozessdaten gehören nie zu diesen Aufzeichnungen.",
            "What you type, chat messages and the contents of your process data are never part of these records.",
          ),
          t(
            "Unter Settings → Privacy kannst du alle deine Daten herunterladen und dein Konto löschen.",
            "Under Settings → Privacy you can download all your data and delete your account.",
          ),
        ],
      ],
    },
    {
      title: t("Dein Konto", "Your account"),
      body: [
        t(
          "Für die Anmeldung speichert der Anmeldedienst (Keycloak, auf demselben Server) deinen Namen, deine E-Mail-Adresse, deinen Benutzernamen und, wenn du eines hast, dein Passwort als Prüfsumme. Meldest du dich über deine Hochschule oder einen anderen Anbieter an, bekommt MATE diese Angaben von dort. Solange du angemeldet bist, hält der Anmeldedienst auch deine IP-Adresse fest.",
          "To sign you in, the sign-in service (Keycloak, on the same server) stores your name, email address, username and, if you have one, your password as a hash. If you sign in through your university or another provider, MATE receives these details from there. While you are signed in, the sign-in service also keeps your IP address.",
        ),
        t(
          "MATE selbst speichert davon Name, E-Mail-Adresse, Benutzername sowie den Zeitpunkt deiner ersten und letzten Nutzung, dazu deine Einstellungen.",
          "MATE itself stores your name, email address, username and the time you first and last used it, plus your settings.",
        ),
        t(
          "Rechtsgrundlage: Art. 6 Abs. 1 lit. b DSGVO (Bereitstellung des Dienstes, den du nutzen möchtest), bei öffentlichen Stellen Art. 6 Abs. 1 lit. e DSGVO.",
          "Legal basis: Art. 6(1)(b) GDPR (providing the service you want to use), for public bodies Art. 6(1)(e) GDPR.",
        ),
      ],
    },
    {
      title: t("Deine Inhalte", "Your content"),
      body: [
        t(
          "MATE speichert, was du hochlädst und anlegst: Prozessdaten (Event Logs), Änderungen daran, Ergebnisse der Module, Dashboards, Ordner und Module, die du hochlädst. Enthalten deine Prozessdaten personenbezogene Daten anderer, bist du dafür verantwortlich, dass du sie hier verarbeiten darfst.",
          "MATE stores what you upload and create: process data (event logs), changes to it, results of modules, dashboards, folders and modules you upload. If your process data contains personal data of others, you are responsible for being allowed to process it here.",
        ),
        t(
          "Das bleibt gespeichert, bis du es löschst. Löschst du ein Event Log, werden seine Dateien entfernt; ein Eintrag mit Name und Spaltennamen bleibt, bis du dein Konto löschst.",
          "This stays until you delete it. When you delete an event log, its files are removed; an entry with its name and column names stays until you delete your account.",
        ),
        t(
          "Teilst du ein Dashboard, sehen die Empfänger die Ergebnisse darauf und deinen Namen. Mitglieder eines gemeinsamen Teams sehen Name und E-Mail-Adresse voneinander.",
          "If you share a dashboard, the recipients see the results on it and your name. Members of the same team see each other's name and email address.",
        ),
      ],
    },
    {
      title: t("Aufzeichnung der Nutzung", "Usage records"),
      body: [
        t(
          "Damit der Betreiber sieht, welche Funktionen genutzt werden und wo etwas hakt, und für Forschung zur Benutzung von Process-Mining-Werkzeugen, zeichnet MATE auf:",
          "So that the operator sees which functions are used and where people get stuck, and for research on how process mining tools are used, MATE records:",
        ),
        [
          t(
            "welche Seiten und Funktionen du öffnest und startest, mit Dauer und ob es geklappt hat,",
            "which pages and functions you open and start, how long they took and whether they worked,",
          ),
          t(
            "Klicks: Art und Stelle des Elements, nicht seine Beschriftung,",
            "clicks: the kind and place of the element, not what it says,",
          ),
          t(
            "dass ein Feld geändert, etwas kopiert oder ein Tastenkürzel benutzt wurde, nicht den Inhalt,",
            "that a field was changed, something was copied or a shortcut was used, not the content,",
          ),
          t(
            "Mausbewegungen in Stichproben, Scrolltiefe, Ladezeiten und Fehlerarten,",
            "samples of mouse movement, scroll depth, loading times and kinds of errors,",
          ),
          t(
            "Fenstergröße, Geräteart, Sprache und Zeitzone des Browsers.",
            "window size, kind of device, language and time zone of the browser.",
          ),
        ],
        t(
          `Jede Aufzeichnung ist deinem Konto zugeordnet und trägt die Zeit; sie ist also nicht anonym. Sie wird nach ${days(info.usage_retention_days)} gelöscht, auf Wunsch früher. Administratoren können sie lesen und exportieren.`,
          `Every record belongs to your account and carries the time, so it is not anonymous. It is deleted after ${days(info.usage_retention_days)}, or earlier if you choose so. Administrators can read and export the records.`,
        ),
        t(
          "Rechtsgrundlage ist deine Einwilligung (Art. 6 Abs. 1 lit. a DSGVO, § 25 Abs. 1 TDDDG). Sie ist freiwillig, MATE funktioniert ohne sie genauso. Du kannst sie jederzeit unter Settings → Privacy widerrufen und die Aufzeichnungen dort löschen; was bis dahin geschah, bleibt rechtmäßig.",
          "The legal basis is your consent (Art. 6(1)(a) GDPR, section 25(1) TDDDG). It is voluntary, and MATE works the same without it. You can withdraw it at any time under Settings → Privacy and delete the records there; what happened before stays lawful.",
        ),
      ],
    },
    {
      title: t("KI-Funktionen", "AI functions"),
      body: [
        t(
          "KI-Funktionen sind aus, bis du oder ein Administrator einen Anbieter einrichtet. Dann schickt MATE deine Chatnachrichten, den Aufbau der Seite, auf der du bist, und bei Modulen mit KI die dafür nötigen Daten an diesen Anbieter: Anthropic, OpenAI, UniGPT (Universität Münster) oder einen selbst eingetragenen. Namen und Kennzahlen deiner Prozesse gehen aus dem Chat nur mit, wenn du es unter Settings → AI erlaubst.",
          "AI functions are off until you or an administrator sets up a provider. MATE then sends your chat messages, the structure of the page you are on and, for modules that use AI, the data they need to that provider: Anthropic, OpenAI, UniGPT (University of Münster) or one entered by hand. Names and figures of your processes are only sent from the chat if you allow it under Settings → AI.",
        ),
        t(
          "Anthropic und OpenAI verarbeiten Daten auch in den USA. Es gelten deren Datenschutzbestimmungen und der Vertrag, zu dem der benutzte Schlüssel gehört. Rechtsgrundlage: Art. 6 Abs. 1 lit. b DSGVO, weil du die Funktion aufrufst.",
          "Anthropic and OpenAI also process data in the USA. Their privacy terms apply, and the contract the key in use belongs to. Legal basis: Art. 6(1)(b) GDPR, because you call the function.",
        ),
        t(
          "MATE speichert Chats nicht auf dem Server. Deine Schlüssel liegen verschlüsselt in der Datenbank und werden nie wieder angezeigt.",
          "MATE does not store chats on the server. Your keys are encrypted in the database and never shown again.",
        ),
      ],
    },
    {
      title: t("Wer deine Daten sieht", "Who sees your data"),
      body: [
        [
          t(
            "Administratoren dieses MATE: Konten (Name, E-Mail-Adresse, letzte Nutzung), Nutzungsaufzeichnungen und laufende Aufgaben. Sie können außerdem Event Logs herunterladen und die Datenbank exportieren.",
            "Administrators of this MATE: accounts (name, email address, last use), usage records and running jobs. They can also download event logs and export the database.",
          ),
          t(
            "Personen, mit denen du ein Dashboard teilst.",
            "People you share a dashboard with.",
          ),
          t(
            "KI-Anbieter, wie oben beschrieben.",
            "AI providers, as described above.",
          ),
          ...(info.datasets
            ? [
                t(
                  "Alle angemeldeten Personen, wenn du einen Datensatz veröffentlichst.",
                  "Everyone who is signed in, if you publish a dataset.",
                ),
              ]
            : []),
          ...(info.module_upload
            ? [
                t(
                  "Administratoren sehen Module, die du hochlädst, und nach der Freigabe können alle sie benutzen. Rückmeldungen zu einem Modul gehen mit deinem Namen an die Administratoren und die Person, die es hochgeladen hat.",
                  "Administrators see modules you upload, and everyone can use them once approved. Feedback on a module goes, with your name, to the administrators and the person who uploaded it.",
                ),
              ]
            : []),
          ...(info.object_storage
            ? [
                t(
                  "Der Betreiber des Objektspeichers, in dem MATE Dateien ablegt.",
                  "The operator of the object storage MATE keeps files in.",
                ),
              ]
            : []),
        ],
        t(
          "Darüber hinaus gibt MATE nichts weiter. Es gibt keine Werbung, keine fremden Analysedienste und keine automatisierten Entscheidungen über dich.",
          "MATE passes on nothing else. There is no advertising, no third-party analytics and no automated decision about you.",
        ),
      ],
    },
    {
      title: t("Wie lange etwas bleibt", "How long things stay"),
      body: [
        [
          t(
            `Nutzungsaufzeichnungen: ${days(info.usage_retention_days)} oder kürzer, wenn du es so einstellst.`,
            `Usage records: ${days(info.usage_retention_days)}, or less if you choose so.`,
          ),
          info.job_retention_days > 0
            ? t(
                `Verlauf abgeschlossener Aufgaben, zum Beispiel Importe mit Dateinamen: ${days(info.job_retention_days)}.`,
                `History of finished jobs, for example imports with file names: ${days(info.job_retention_days)}.`,
              )
            : t(
                "Verlauf abgeschlossener Aufgaben, zum Beispiel Importe mit Dateinamen: bis zur Löschung deines Kontos.",
                "History of finished jobs, for example imports with file names: until you delete your account.",
              ),
          t(
            `Rückmeldungen zu Modulen: ${days(info.feedback_retention_days)}.`,
            `Feedback on modules: ${days(info.feedback_retention_days)}.`,
          ),
          t(
            "Technische Protokolle des Servers: begrenzt nach Größe, ältere Einträge werden überschrieben. Sie enthalten Kennungen von Konten und Fehlermeldungen.",
            "Technical logs of the server: limited by size, older entries are overwritten. They contain account identifiers and error messages.",
          ),
          t(
            `Sicherungskopien der Datenbank und der Dateien: ${days(info.backup_retention_days)}. Gelöschtes verschwindet also spätestens danach auch dort.`,
            `Backups of the database and the files: ${days(info.backup_retention_days)}. What you delete is gone from them after that, too.`,
          ),
          t(
            "Alles andere: bis du es löschst oder dein Konto löschst. Vom gelöschten Konto bleibt 90 Tage lang nur seine Kennung mit dem Zeitpunkt, damit alte Anmeldungen es nicht wiederherstellen.",
            "Everything else: until you delete it or your account. Of a deleted account only its identifier and the time remain, for 90 days, so that old sign-ins cannot bring it back.",
          ),
          ...(info.datasets || info.module_upload
            ? [
                t(
                  "Veröffentlichte Datensätze und freigegebene Module bleiben nach der Löschung deines Kontos verfügbar, ohne Verknüpfung mit dir. Einen Namen, den du selbst in die Beschreibung geschrieben hast, entferne vorher.",
                  "Published datasets and approved modules stay available after you delete your account, without a link to you. Remove a name you wrote into the description yourself before that.",
                ),
              ]
            : []),
        ],
      ],
    },
    {
      title: t("Cookies und Speicher im Browser", "Cookies and browser storage"),
      body: [
        t(
          "MATE setzt nur Cookies, die für die Anmeldung nötig sind (sie enden spätestens nach 24 Stunden), und eines, das sich ein Jahr lang merkt, auf welchem Weg du dich zuletzt angemeldet hast. Im Speicher des Browsers liegen Einstellungen der Oberfläche und, nur wenn du zugestimmt hast, eine Kennung für die Nutzungsaufzeichnung. Rechtsgrundlage für das Nötige: § 25 Abs. 2 TDDDG.",
          "MATE only sets cookies that signing in needs (they end after 24 hours at the latest), and one that remembers for a year which way you last signed in. The browser's storage holds settings of the interface and, only if you agreed, an identifier for the usage records. Legal basis for what is necessary: section 25(2) TDDDG.",
        ),
      ],
    },
    {
      title: t("Deine Rechte", "Your rights"),
      body: [
        t(
          "Du hast das Recht auf Auskunft, Berichtigung, Löschung, Einschränkung der Verarbeitung und Datenübertragbarkeit, und du kannst der Verarbeitung widersprechen (Art. 15 bis 21 DSGVO). Das meiste geht direkt unter Settings → Privacy; sonst schreib an die oben genannte Stelle.",
          "You have the right to access, rectification, erasure, restriction of processing and data portability, and you can object to processing (Art. 15 to 21 GDPR). Most of it works directly under Settings → Privacy; otherwise write to the contact above.",
        ),
        t(
          `Du kannst dich außerdem bei einer Aufsichtsbehörde beschweren${info.operator.privacy_authority ? `, zum Beispiel: ${info.operator.privacy_authority}` : ""}.`,
          `You can also complain to a supervisory authority${info.operator.privacy_authority ? `, for example: ${info.operator.privacy_authority}` : ""}.`,
        ),
        t(
          "Ohne Konto und die dafür nötigen Angaben kannst du MATE nicht benutzen. Alles Weitere ist freiwillig.",
          "You cannot use MATE without an account and the details it needs. Everything else is voluntary.",
        ),
      ],
    },
  ];
  return sections;
}
