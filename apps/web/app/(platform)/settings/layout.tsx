import { LegalLinks } from "@/components/legal/legal-links";
import { SettingsTabs } from "@/components/settings/settings-tabs";
import { PageContainer } from "@/components/page";

export default function SettingsLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <PageContainer>
      <SettingsTabs />
      <div className="pt-6">{children}</div>
      {/* The foot of the sidebar has them too, but not while it is collapsed (always on phones). */}
      <LegalLinks className="pt-8" />
    </PageContainer>
  );
}
