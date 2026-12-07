export function dashboardOrganizationLabel(user, includeDetachment = false) {
  return [
    includeDetachment ? user?.detachment_name : null,
    user?.company_name || (user?.company_code ? `${user.company_code} COY` : null),
    user?.battalion_name,
  ]
    .filter(Boolean)
    .join("/");
}
