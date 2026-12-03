// R1 fixture (issue-pilot #167): variable declarations with call
// initializers at file scope and inside a function, plus a function-pointer
// declaration and a function prototype (which must KEEP its symbol).
#include "r1_decl.hpp"

static int helper(int x) { return x + 1; }

static int rc = helper(41);            // file-scope decl with call initializer

int (*fp)(int) = helper;               // function-pointer declaration

int Worker::run(int value) {
  int local = helper(value);           // in-function decl with call initializer
  return local + rc + fp(local);
}
