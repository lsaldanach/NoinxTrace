import type { Metadata } from "next";
import { connection } from "next/server";

import "@xyflow/react/style.css";
import "./globals.css";

export const metadata: Metadata = {
  title: { default: "NoinxTrace", template: "%s · NoinxTrace" },
  description: "Explore traces from agent workflows.",
};

export default async function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  await connection();

  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
