
#include <string>
extern "C" {
void* bambu_network_create_agent(std::string);
int bambu_network_set_config_dir(void*, std::string);
int bambu_network_set_country_code(void*, std::string);
int bambu_network_start(void*);
int bambu_network_destroy_agent(void*);

int initialize_agent(const char* dir, void** agent) noexcept {
    try {
        *agent = bambu_network_create_agent(dir);
        if (!*agent) return -1;
        int rc = bambu_network_set_config_dir(*agent, dir);
        if (rc) return rc;
        rc = bambu_network_set_country_code(*agent, "CN");
        if (rc) return rc;
        return bambu_network_start(*agent);
    } catch (...) { return -2; }
}
int close_agent(void* agent) noexcept {
    try { return bambu_network_destroy_agent(agent); }
    catch (...) { return -3; }
}
}

extern "C" {
int bambu_network_get_user_print_info(void*, unsigned int*, std::string*);
int refresh_inventory(void* agent, unsigned int* status) noexcept {
    try {
        std::string response;
        return bambu_network_get_user_print_info(agent, status, &response);
    } catch (...) { return -2; }
}
}
