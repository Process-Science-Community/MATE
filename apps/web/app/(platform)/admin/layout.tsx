import { auth } from "@/auth";
import { AdminOnly } from "@/components/admin/admin-only";
import { AdminTabs } from "@/components/admin/admin-tabs";
import { PageContainer } from "@/components/page";

export default async function AdminLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  // A clear answer instead of tabs that all fail; the API checks the role itself.
  const session = await auth();
  if (!session?.user.isAdmin) {
    return (
      <PageContainer>
        <AdminOnly />
      </PageContainer>
    );
  }
  return (
    <PageContainer>
      <AdminTabs />
      <div className="pt-6">{children}</div>
    </PageContainer>
  );
}
