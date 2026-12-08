export function dashboardOrganizationLabel(user, includeDetachment = false) {
  const detachmentName = String(user?.detachment_name || "").trim();
  const visibleDetachmentName = includeDetachment
    && detachmentName.toLowerCase() !== "main detachment"
    ? detachmentName
    : null;

  return [
    visibleDetachmentName,
    user?.company_name || (user?.company_code ? `${user.company_code} COY` : null),
    user?.battalion_name,
  ]
    .filter(Boolean)
    .join("/");
}
