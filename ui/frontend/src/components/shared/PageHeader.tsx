/**
 * PageHeader - the shared title block every top-level tab opens with.
 *
 * Keeps the serif title, muted one-line description and right-aligned
 * actions identical across tabs so the app reads as one product.
 */

import React from "react";

interface PageHeaderProps {
  title: string;
  description?: React.ReactNode;
  actions?: React.ReactNode;
}

export const PageHeader: React.FC<PageHeaderProps> = ({ title, description, actions }) => (
  <div className="page-header">
    <div className="page-header-text">
      <h2 className="page-title">{title}</h2>
      {description && <p className="page-description">{description}</p>}
    </div>
    {actions && <div className="page-header-actions">{actions}</div>}
  </div>
);
