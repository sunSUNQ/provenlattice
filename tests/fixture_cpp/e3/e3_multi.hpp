// E3 fixture (issue-pilot#156): cross-file shape — declaration in header,
// definition in source.
#pragma once

int helper_hpp();

class Remote {
public:
    int ping();
};
