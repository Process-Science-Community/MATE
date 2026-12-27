import type { Metadata } from "next";

import {
  Filled,
  LegalPage,
  LegalSection,
  OperatorAddress,
  OperatorContact,
} from "@/components/legal/legal-page";
import { loadLegalInfo, pickLanguage } from "@/lib/legal/load";
import { privacyPolicy } from "@/lib/legal/privacy-policy";

export const metadata: Metadata = { title: "Privacy policy – MATE" };

export default async function PrivacyPolicyPage({
  searchParams,
}: {
  searchParams: Promise<{ lang?: string | string[] }>;
}) {
  const lang = await pickLanguage((await searchParams).lang);
  const info = await loadLegalInfo();
  const de = lang === "de";

  return (
    <LegalPage
      path="/legal/privacy"
      lang={lang}
      title={de ? "Datenschutzerklärung" : "Privacy policy"}
      info={info}
    >
      {info && (
        <>
          <LegalSection title={de ? "Verantwortlich" : "Controller"}>
            <OperatorAddress info={info} lang={lang} />
            <OperatorContact info={info} lang={lang} />
            <p>
              {de ? "Datenschutzbeauftragte Person: " : "Data protection officer: "}
              <Filled value={info.operator.privacy_contact} lang={lang} />
            </p>
          </LegalSection>
          {privacyPolicy(info, lang).map((section) => (
            <LegalSection key={section.title} title={section.title}>
              {section.body.map((part, i) =>
                typeof part === "string" ? (
                  <p key={i}>{part}</p>
                ) : (
                  <ul key={i} className="list-disc space-y-1.5 pl-5">
                    {part.map((item) => (
                      <li key={item}>{item}</li>
                    ))}
                  </ul>
                ),
              )}
            </LegalSection>
          ))}
        </>
      )}
    </LegalPage>
  );
}
