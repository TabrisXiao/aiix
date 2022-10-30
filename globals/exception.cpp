
#include "exception.hpp"

void runtime_exception(bool key, std::string message)
{
    try
    {
        if (key)
            throw std::runtime_error(message);
    }
    catch (std::runtime_error e)
    {
        std::cerr << e.what() << std::endl;
    }
}