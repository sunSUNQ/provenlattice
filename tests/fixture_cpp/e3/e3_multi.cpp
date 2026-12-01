// E3 fixture (issue-pilot#156): cross-file out-of-line definition.
#include "e3_multi.hpp"

int helper_hpp() { return 1; }

int Remote::ping() {
    return helper_hpp();               // owner must be "Remote.ping"
}
