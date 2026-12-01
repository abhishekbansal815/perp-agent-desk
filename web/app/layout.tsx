import "./globals.css";
import Shell from "@/components/Shell";

export const metadata = { title: "Perp Desk", description: "Multi-agent perp trading desk" };

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        <Shell>{children}</Shell>
      </body>
    </html>
  );
}
