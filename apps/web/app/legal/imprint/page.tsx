import type { Metadata } from "next";

import {
  Filled,
  LegalPage,
  LegalSection,
  OperatorAddress,
  OperatorContact,
} from "@/components/legal/legal-page";
import { loadLegalInfo, pickLanguage } from "@/lib/legal/load";

export const metadata: Metadata = { title: "Impressum – MATE" };

export default async function ImprintPage({
  searchParams,
}: {
  searchParams: Promise<{ lang?: string | string[] }>;
}) {
  const lang = await pickLanguage((await searchParams).lang);
  const info = await loadLegalInfo();
  const de = lang === "de";

  return (
    <LegalPage
      path="/legal/imprint"
      lang={lang}
      title={de ? "Impressum" : "Legal notice (Impressum)"}
      info={info}
    >
      {info && (
        <>
          <LegalSection title={de ? "Angaben gemäß § 5 DDG" : "Information under section 5 DDG"}>
            <OperatorAddress info={info} lang={lang} />
            <p>
              {de ? "Vertreten durch: " : "Represented by: "}
              <Filled value={info.operator.representative} lang={lang} />
            </p>
          </LegalSection>
          <LegalSection title={de ? "Kontakt" : "Contact"}>
            <OperatorContact info={info} lang={lang} />
          </LegalSection>
          <LegalSection title={de ? "Inhalte der Nutzerinnen und Nutzer" : "Content of users"}>
            <p>
              {de
                ? "Hochgeladene Prozessdaten, veröffentlichte Datensätze und hochgeladene Module stammen von den jeweiligen Nutzerinnen und Nutzern. Hinweise auf rechtswidrige Inhalte nimmt der Betreiber unter der oben genannten Adresse entgegen."
                : "Uploaded process data, published datasets and uploaded modules come from the respective users. Report unlawful content to the operator at the address above."}
            </p>
          </LegalSection>
        </>
      )}
    </LegalPage>
  );
}
