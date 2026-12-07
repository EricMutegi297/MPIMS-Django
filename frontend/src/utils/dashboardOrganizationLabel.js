export function dashboardOrganizationLabel(user, includeDetachment = false) {
  const companyLabel = user?.company_code
    ? `${user.company_code} COY`
    : user?.company_name;

  return [
    includeDetachment ? user?.detachment_name : null,
    companyLabel,
    user?.battalion_name,
  ]
    .filter(Boolean)
    .join("/");
}
