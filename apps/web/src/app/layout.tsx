import type { Metadata } from "next";

import "./globals.css";

export const metadata: Metadata = {
  title: { default: "NoinxTrace", template: "%s · NoinxTrace" },
  description: "Explore local synthetic telemetry from agent workflows.",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
