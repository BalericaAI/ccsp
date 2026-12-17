# The scan VM has no external IP and no inbound rules. Its source address is
# its internal IP in `subnetwork`, and its identity is the scan service account:
# allow inbound on target firewalls from that SA (same VPC) or from the subnet
# range (peered VPCs).

data "google_compute_subnetwork" "scan" {
  self_link = var.subnetwork
}

resource "google_compute_router" "nat" {
  count   = var.create_nat ? 1 : 0
  name    = "${var.name_prefix}-nat-router"
  region  = var.region
  network = var.network
}

resource "google_compute_router_nat" "nat" {
  count                              = var.create_nat ? 1 : 0
  name                               = "${var.name_prefix}-nat"
  router                             = google_compute_router.nat[0].name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "LIST_OF_SUBNETWORKS"

  subnetwork {
    name                    = var.subnetwork
    source_ip_ranges_to_nat = ["ALL_IP_RANGES"]
  }

  log_config {
    enable = true
    filter = "ERRORS_ONLY"
  }
}

resource "google_compute_firewall" "iap_ssh" {
  count                   = var.enable_iap_ssh ? 1 : 0
  name                    = "${var.name_prefix}-scan-iap-ssh"
  network                 = var.network
  direction               = "INGRESS"
  source_ranges           = ["35.235.240.0/20"] # Google IAP TCP forwarding
  target_service_accounts = [google_service_account.scan.email]

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}
