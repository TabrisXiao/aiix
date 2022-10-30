
#ifndef EXCEPTION_HPP
#define EXCEPTION_HPP
#include <iostream>
#include <exception>

void runtime_exception(bool key, std::string message, std::string funcID="", std::string filename="", int line=0);

#define RUNTIME_ERROR(key, message)\
    runtime_exception(key, message, __func__, __FILE__, __LINE__)

#endif